"""Deterministic scoring and contamination diagnostics for canonical agent traces."""
from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import duckdb

from engine import p15_evaluation
from engine.lib import db, resources
from engine.lib.provenance import canonical_sha256
from engine.lib.settings import DATA_DIR, DEFAULT_DB, REPO_ROOT
from engine.lib.util import table_exists
from farm.agent_evaluation_analysis import (
    contamination_diagnostics,
    coverage,
    expected_windows,
    paired_metrics,
    signed_return,
)
from tools import agent_trial_register

from .agent_evaluation import (
    HORIZONS,
    POLICIES,
    POLICY_EVALUATION_STARTS,
    EvaluationError,
    in_evaluation_cohort,
    init_schema,
    validate_p15_evidence,
)

SCHEMA_VERSION = 2
VALIDATION_EXIT_STATUS = 75
DEFAULT_OUTPUT = DATA_DIR / "reports" / "agent-evaluation.json"
DEFAULT_P15_OUTPUT = DATA_DIR / "reports" / "agent-eval" / "p15.md"
DEFAULT_CONTAMINATION = (REPO_ROOT / "data" / "reports" / "experiments"
                         / "agent-2022-replay-v1" / "result.json")
DEFAULT_CONTAMINATION_PROBES = (REPO_ROOT / "data" / "reports" / "experiments"
                                / "agent-2022-contamination-probes-v1" / "result.json")
DEFAULT_REGISTRATION = REPO_ROOT / "server" / "agent-cadence-registration.json"
CALIBRATION_BINS = ((0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.0))
def _mean(values: list[float]) -> float | None:
    return None if not values else sum(values) / len(values)
def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[math.ceil(fraction * len(ordered)) - 1]


def _scored_rows(con: duckdb.DuckDBPyConnection) -> list[dict]:
    rows = con.execute(
        "SELECT t.policy_id,t.cadence,t.market_date,t.window_id,t.input_sha256,"
        "t.source_refs,t.latency_ms,t.total_tokens,d.ticker,d.decision,d.action,d.confidence,"
        "l.horizon_sessions,l.net_return,l.net_excess_return,l.maximum_adverse_excursion,"
        "l.maximum_favorable_excursion,l.price_prefix_sha256,t.observed_at "
        "FROM agent_evaluation_traces t JOIN agent_evaluation_decisions d ON d.trace_id=t.id "
        "LEFT JOIN agent_evaluation_labels l ON l.decision_id=d.id "
        "ORDER BY t.policy_id,t.window_id,d.ticker,l.horizon_sessions"
    ).fetchall()
    return [{
        "policy_id": row[0], "cadence": row[1], "market_date": row[2].isoformat(),
        "window_id": row[3], "input_sha256": row[4],
        "source_refs_sha256": canonical_sha256(json.loads(row[5])),
        "latency_ms": float(row[6]), "total_tokens": int(row[7]), "ticker": row[8],
        "decision": row[9], "action": row[10], "confidence": float(row[11]),
        "horizon": None if row[12] is None else int(row[12]),
        "asset_return": row[13], "excess_return": row[14],
        "mae": row[15], "mfe": row[16], "price_prefix_sha256": row[17],
        "is_first_window": True,
    } for row in rows if in_evaluation_cohort(
        row[0], row[18].replace(tzinfo=timezone.utc)
    )]


def _registered_first_windows(
    con: duckdb.DuckDBPyConnection,
    generated_at: datetime,
    registration_path: Path,
) -> set[str]:
    try:
        registration = json.loads(registration_path.read_text())
        start = datetime.fromisoformat(
            registration["evaluation_start_at"].replace("Z", "+00:00")
        ).astimezone(timezone.utc)
        sessions = [row[0] for row in con.execute(
            "SELECT DISTINCT date FROM prices WHERE ticker='SPY' AND date>=? AND date<? "
            "ORDER BY date",
            [start.date(), generated_at.date()],
        ).fetchall()]
        due = expected_windows(start, generated_at, sessions, registration["variants"])
    except (KeyError, OSError, TypeError, ValueError, duckdb.Error):
        return set()
    first = {}
    for window_id in sorted(item for item in due if not item.startswith("nightly:")):
        policy_id, window = window_id.split(":", 1)
        first.setdefault((policy_id, window[:10]), window_id)
    return set(first.values())


def _common_entry_rows(
    con: duckdb.DuckDBPyConnection,
    first_windows: set[str],
) -> list[dict]:
    if not table_exists(con, "agent_evaluation_labels_v2"):
        return []
    rows = con.execute(
        "SELECT t.policy_id,t.cadence,t.market_date,t.window_id,t.input_sha256,"
        "t.source_refs,t.latency_ms,t.total_tokens,d.ticker,d.decision,d.action,d.confidence,"
        "l.horizon_sessions,l.net_return,l.net_excess_return,l.maximum_adverse_excursion,"
        "l.maximum_favorable_excursion,l.price_prefix_sha256,l.label_basis,t.observed_at "
        "FROM agent_evaluation_traces t JOIN agent_evaluation_decisions d ON d.trace_id=t.id "
        "JOIN agent_evaluation_labels_v2 l ON l.decision_id=d.id "
        "WHERE l.label_basis='common_entry' AND d.decision<>'unavailable' "
        "ORDER BY t.policy_id,t.window_id,d.ticker,l.horizon_sessions"
    ).fetchall()
    return [{
        "policy_id": row[0], "cadence": row[1], "market_date": row[2].isoformat(),
        "window_id": row[3], "input_sha256": row[4],
        "source_refs_sha256": canonical_sha256(json.loads(row[5])),
        "latency_ms": float(row[6]), "total_tokens": int(row[7]), "ticker": row[8],
        "decision": row[9], "action": row[10], "confidence": float(row[11]),
        "horizon": int(row[12]), "asset_return": row[13], "excess_return": row[14],
        "mae": row[15], "mfe": row[16], "price_prefix_sha256": row[17],
        "label_basis": row[18],
        "is_first_window": row[1] == "nightly" or row[3] in first_windows,
    } for row in rows if in_evaluation_cohort(
        row[0], row[19].replace(tzinfo=timezone.utc)
    )]


def _horizon_metrics(rows: list[dict]) -> dict:
    actionable = [row for row in rows if row["action"] != "none"]
    correctness = [1.0 if signed_return(row) > 0 else 0.0 for row in actionable]
    confusion = {
        "true_positive": sum(row["action"] == "buy" and correct == 1
                             for row, correct in zip(actionable, correctness, strict=True)),
        "false_positive": sum(row["action"] == "buy" and correct == 0
                              for row, correct in zip(actionable, correctness, strict=True)),
        "true_negative": sum(row["action"] == "sell" and correct == 1
                             for row, correct in zip(actionable, correctness, strict=True)),
        "false_negative": sum(row["action"] == "sell" and correct == 0
                              for row, correct in zip(actionable, correctness, strict=True)),
    }
    return {
        "labeled_action_count": len(actionable),
        "directional_accuracy": _mean(correctness),
        "confusion_matrix": confusion,
        "brier_score": _mean([(row["confidence"] - correct) ** 2
                                for row, correct in zip(actionable, correctness, strict=True)]),
        "mean_signed_return": _mean([signed_return(row) for row in actionable]),
        "mean_excess_return": _mean([float(row["excess_return"]) for row in actionable]),
        "mean_adverse_excursion": _mean([float(row["mae"]) for row in actionable]),
        "mean_favorable_excursion": _mean([float(row["mfe"]) for row in actionable]),
        "agent_vs_long_candidate_delta": _mean(
            [signed_return(row) - float(row["asset_return"]) for row in rows]
        ),
        "agent_vs_cash_delta": _mean([signed_return(row) for row in rows]),
    }


def _policy_metrics(rows: list[dict], trace_rows: list[dict]) -> dict:
    decisions = {
        (row["window_id"], row["ticker"]): row
        for row in rows
        if row["decision"] != "unavailable"
    }
    actionable = [row for row in rows if row["horizon"] is not None and row["action"] != "none"]
    correctness = [1.0 if signed_return(row) > 0 else 0.0 for row in actionable]
    brier = [(row["confidence"] - correct) ** 2
             for row, correct in zip(actionable, correctness, strict=True)]
    calibration = []
    for low, high in CALIBRATION_BINS:
        members = [(row, correct) for row, correct in zip(actionable, correctness, strict=True)
                   if low <= row["confidence"] <= high
                   and (row["confidence"] < high or high == 1.0)]
        calibration.append({
            "lower": low, "upper": high, "count": len(members),
            "mean_confidence": _mean([item[0]["confidence"] for item in members]),
            "observed_accuracy": _mean([item[1] for item in members]),
        })
    return {
        "trace_count": len({row["window_id"] for row in trace_rows}),
        "decision_count": len(decisions),
        "abstention_rate": _mean([1.0 if row["action"] == "none" else 0.0
                                    for row in decisions.values()]),
        "labeled_action_count": len(actionable),
        "directional_accuracy": _mean(correctness), "brier_score": _mean(brier),
        "mean_signed_return": _mean([signed_return(row) for row in actionable]),
        "mean_excess_return": _mean([float(row["excess_return"]) for row in actionable]),
        "mean_adverse_excursion": _mean([float(row["mae"]) for row in actionable]),
        "mean_favorable_excursion": _mean([float(row["mfe"]) for row in actionable]),
        "by_horizon": {str(horizon): _horizon_metrics(
            [row for row in rows if row["horizon"] == horizon]
        ) for horizon in HORIZONS},
        "mean_latency_ms": _mean([row["latency_ms"] for row in trace_rows]),
        "p95_latency_ms": _percentile([row["latency_ms"] for row in trace_rows], 0.95),
        "total_tokens": sum(row["total_tokens"] for row in trace_rows),
        "calibration": calibration,
        "forecast_error": {"status": "unavailable",
                           "reason": "forward policy does not emit a numeric return forecast"},
    }


def _operations(con: duckdb.DuckDBPyConnection) -> dict:
    result = {
        "order_count": 0, "fill_count": 0, "rejection_rate": None,
        "fill_rate": None, "exit_rule_count": 0, "completed_exit_count": 0,
        "exit_rate": None, "turnover_notional": 0.0, "turnover_over_initial_cash": None,
        "maximum_drawdown": None, "alert_open_count": 0, "alert_terminal_count": 0,
        "alert_trigger_rate": None, "alert_precision": None,
        "alert_precision_count": 0,
        "mean_total_shortfall_bps": None,
        "mean_cost_bps": None, "mean_order_to_fill_sessions": None,
        "timestamp_latency_observations": 0,
    }
    if table_exists(con, "daily_opportunity_execution_quality"):
        quality = con.execute(
            "SELECT q.total_shortfall_bps,q.cost_bps,q.order_to_fill_sessions,"
            "q.decision_to_tool_ms,q.tool_latency_ms,q.tool_to_order_ms,f.qty*f.fill_px "
            "FROM daily_opportunity_execution_quality q JOIN sim_fills f USING(order_id) "
            "ORDER BY order_id"
        ).fetchall()
        result.update(
            fill_count=len(quality),
            mean_total_shortfall_bps=_mean([float(row[0]) for row in quality]),
            mean_cost_bps=_mean([float(row[1]) for row in quality]),
            mean_order_to_fill_sessions=_mean([float(row[2]) for row in quality]),
            timestamp_latency_observations=sum(
                all(value is not None for value in row[3:6]) for row in quality
            ), turnover_notional=sum(abs(float(row[6])) for row in quality),
        )
    if table_exists(con, "daily_opportunity_order_attribution"):
        entry_orders = con.execute(
            "SELECT o.status FROM daily_opportunity_order_attribution a "
            "JOIN sim_orders o ON o.id=a.order_id"
        ).fetchall()
    else:
        entry_orders = []
    if table_exists(con, "daily_opportunity_exit_events"):
        exit_orders = con.execute(
            "SELECT o.status FROM daily_opportunity_exit_events e "
            "JOIN sim_orders o ON o.id=e.exit_order_id"
        ).fetchall()
    else:
        exit_orders = []
    statuses = [row[0] for row in (*entry_orders, *exit_orders)]
    result["order_count"] = len(statuses)
    result["fill_rate"] = _mean([float(status == "filled") for status in statuses])
    result["rejection_rate"] = _mean([float(status == "rejected") for status in statuses])
    if table_exists(con, "daily_opportunity_exit_rules"):
        result["exit_rule_count"] = int(con.execute(
            "SELECT COUNT(*) FROM daily_opportunity_exit_rules"
        ).fetchone()[0])
        result["completed_exit_count"] = sum(row[0] == "filled" for row in exit_orders)
        result["exit_rate"] = (None if not result["exit_rule_count"] else
                               result["completed_exit_count"] / result["exit_rule_count"])
    if table_exists(con, "portfolios"):
        row = con.execute(
            "SELECT initial_cash FROM portfolios WHERE id='daily_opportunity_agent_v1'"
        ).fetchone()
        if row and row[0]:
            result["turnover_over_initial_cash"] = result["turnover_notional"] / float(row[0])
    if table_exists(con, "sim_equity"):
        equity = [float(row[0]) for row in con.execute(
            "SELECT equity FROM sim_equity WHERE portfolio_id='daily_opportunity_agent_v1' "
            "ORDER BY date"
        ).fetchall()]
        peak, drawdown = None, 0.0
        for value in equity:
            peak = value if peak is None else max(peak, value)
            drawdown = min(drawdown, value / peak - 1)
        result["maximum_drawdown"] = None if not equity else drawdown
    if table_exists(con, "daily_opportunity_alert_events"):
        counts = dict(con.execute(
            "SELECT event_type,COUNT(*) FROM daily_opportunity_alert_events GROUP BY event_type"
        ).fetchall())
        triggered, expired = int(counts.get("triggered", 0)), int(counts.get("expired", 0))
        result["alert_open_count"] = int(counts.get("opened", 0)) - triggered - expired
        result["alert_terminal_count"] = triggered + expired
        result["alert_trigger_rate"] = (
            None if not triggered + expired else triggered / (triggered + expired)
        )
        outcomes = con.execute(
            "SELECT a.direction,a.trigger_price,p.close FROM daily_opportunity_alerts a "
            "JOIN daily_opportunity_alert_events e ON e.alert_id=a.id AND e.event_type='triggered' "
            "JOIN prices p ON p.ticker=a.ticker AND p.date=(SELECT MIN(p2.date) FROM prices p2 "
            "WHERE p2.ticker=a.ticker AND p2.date>e.market_date AND p2.close>0)"
        ).fetchall()
        result["alert_precision_count"] = len(outcomes)
        result["alert_precision"] = _mean([float(
            (row[0] == "above" and float(row[2]) > float(row[1]))
            or (row[0] == "below" and float(row[2]) < float(row[1]))
        ) for row in outcomes])
    return result


def build_report(
    con: duckdb.DuckDBPyConnection, *, generated_at: datetime,
    contamination_path: Path | None = None, registration_path: Path = DEFAULT_REGISTRATION,
) -> dict:
    label_source_status = validate_p15_evidence(con, generated_at)
    if not table_exists(con, "agent_evaluation_traces"):
        rows = []
    else:
        rows = _scored_rows(con)
    common_rows = _common_entry_rows(
        con, _registered_first_windows(con, generated_at, registration_path)
    )
    trace_rows = {
        (row["policy_id"], row["window_id"]): row for row in rows
    }.values()
    policies = {}
    for policy in POLICIES:
        policy_rows = [row for row in rows if row["policy_id"] == policy]
        policy_traces = [row for row in trace_rows if row["policy_id"] == policy]
        policies[policy] = _policy_metrics(policy_rows, policy_traces)
    provenance = {
        "receipt_count": 0, "fact_count": 0, "sec_filing_fact_count": 0,
        "sec_current_mapping_fact_count": 0, "pit_import_batch_count": 0,
        "pit_import_row_count": 0, "historical_membership_authority": False,
    }
    if table_exists(con, "source_response_receipts"):
        provenance["receipt_count"] = int(con.execute(
            "SELECT COUNT(*) FROM source_response_receipts"
        ).fetchone()[0])
    if table_exists(con, "bitemporal_facts"):
        fact_counts = con.execute(
            "SELECT COUNT(*),COUNT(*) FILTER (WHERE fact_type LIKE 'sec.filing:%'),"
            "COUNT(*) FILTER (WHERE fact_type='sec.current_ticker_mapping') "
            "FROM bitemporal_facts"
        ).fetchone()
        provenance.update(fact_count=int(fact_counts[0]),
                          sec_filing_fact_count=int(fact_counts[1]),
                          sec_current_mapping_fact_count=int(fact_counts[2]))
    if table_exists(con, "pit_import_batches"):
        provenance["pit_import_batch_count"] = int(con.execute(
            "SELECT COUNT(*) FROM pit_import_batches"
        ).fetchone()[0])
        provenance["pit_import_row_count"] = int(con.execute(
            "SELECT COUNT(*) FROM pit_import_rows"
        ).fetchone()[0])
    cohorts = []
    if rows:
        grouped = {}
        for row in con.execute(
            "SELECT policy_id,cadence,prompt_role,model,model_version,"
            "instructions_sha256,observed_at FROM agent_evaluation_traces "
            "ORDER BY policy_id,prompt_role,model,model_version"
        ).fetchall():
            if not in_evaluation_cohort(row[0], row[6].replace(tzinfo=timezone.utc)):
                continue
            key = row[:6]
            grouped[key] = grouped.get(key, 0) + 1
        cohorts = [
            {
                "policy_id": key[0], "cadence": key[1], "prompt_role": key[2],
                "model": key[3], "model_version": key[4],
                "instructions_sha256": key[5], "trace_count": count,
            }
            for key, count in grouped.items()
        ]
    legacy = sorted({row["policy_id"] for row in rows if row["policy_id"] not in POLICIES})
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at.astimezone(timezone.utc).isoformat(),
        "evidence_class": "prospective_forward_only", "promotion_authority": "none",
        **label_source_status,
        "horizons": list(HORIZONS), "policies": policies, "cohorts": cohorts,
        "legacy_policy_ids": legacy,
        "pairs": paired_metrics(common_rows, POLICIES, window_scope="first"),
        "pairs_all_windows": paired_metrics(
            common_rows, POLICIES, window_scope="all"
        ),
        "data_provenance": provenance,
        "coverage": coverage(
            con, rows, generated_at, registration_path, HORIZONS,
            POLICY_EVALUATION_STARTS,
        ),
        "execution": _operations(con),
        "contamination": contamination_diagnostics(tuple(path for path in (
            (contamination_path, DEFAULT_CONTAMINATION_PROBES)
            if contamination_path == DEFAULT_CONTAMINATION else (contamination_path,)
        ) if path is not None)),
        **p15_evaluation.project(con, generated_at=generated_at),
        "trial_count_register": agent_trial_register.project(con, generated_at),
    }


def _model_strata_lines(strata: dict | None) -> list[str]:
    if not strata:
        return []
    lines = ["## Scoring model strata", "",
             f"Model amendment {strata['decided_on']}: {strata['from_model']} to "
             f"{strata['to_model']}. The tests above are pooled across both models; each "
             "decision keeps the model it was made with. The post-switch stratum is a "
             "diagnostic and never changes pass or kill.", ""]
    post = strata.get("post_switch_primary")
    if post is None:
        return [*lines, "- Post-switch: no scoring session yet", ""]
    lines.append(f"- Post-switch from {post['first_market_date']}: "
                 f"{post['scored_session_count']} scored sessions, mean IC difference "
                 f"{post['mean_delta_ic']}")
    lines.extend(f"- {item['portfolio_id']} since {item['start_date']}: return {item['return']} "
                 "(includes positions opened before the switch)"
                 for item in strata["post_switch_books"])
    return [*lines, ""]


def p15_markdown(report: dict) -> str:
    p15, p8, trials = (report["p15"], report["p8_evaluation"],
                       report["trial_count_register"])
    primary, books, preopen, events = (
        p15["primary"], p15["books"], p15["preopen"], p15["events"]
    )
    next_look = primary["next_look"]
    lines = ["# P15 profitability evidence", "", f"Generated: {p15['generated_at']}", "",
             f"Status: **{p15['status']}**", "",
             "This is prospective evidence only. Any pass requires owner review; no broker or "
             "real-capital authority is granted.", "",
             f"Source-revised labels: {report['labels_source_revised']} "
             f"(ids: {report['labels_source_revised_ids']})",
             "Immaterial source revisions: "
             f"{report['labels_source_revised_immaterial']} (settled bars within the price "
             "verifier's tolerance; ids in agent-evaluation.json)",
             f"Source-unverifiable labels: {report['labels_source_unverifiable']} "
             f"(ids: {report['labels_source_unverifiable_ids']})", "",
             "## Primary rank test", "",
             f"- Scored sessions: {primary['scored_session_count']}",
             f"- Insufficient sessions: {primary['insufficient_session_count']}",
             f"- Missing mature labels: {primary['missing_mature_label_count']}",
             f"- Next look: {next_look if next_look is not None else 'complete'} scored sessions",
             f"- Earliest next-look date: {primary.get('earliest_next_look_date')}", "",
             *_model_strata_lines(p15.get("model_strata")),
             "## Comparator books", "", f"Status: {books['status']}"]
    for item in books["books"]:
        lines.append(f"- {item['portfolio_id']}: {item['closed_trade_count']} closed trades, "
                     f"drawdown {item['maximum_drawdown']}")
    for item in books["comparisons"]:
        lines.append(f"- {item['challenger']} vs control: {item['paired_return_count']} pairs, "
                     f"positive lower bound {item['positive_lower_bound']}")
    coverage = preopen.get("coverage")
    lines.extend(["", "## Pre-open", "", f"Status: {preopen['status']}; runs: "
                  f"{preopen['run_count']}" + ("" if coverage is None else
                  f"; reviewed sessions: {coverage['reviewed_session_count']} of "
                  f"{coverage['ai_entry_session_count']} with AI-book entries")])
    if coverage and coverage["unreviewed_sessions"]:
        lines.append("- unreviewed sessions: " + ", ".join(coverage["unreviewed_sessions"]))
    for item in preopen["books"]:
        lines.append(f"- {item['portfolio_id']}: {item['mature_effective_cancel_count']} mature "
                     f"effective cancels, hit rate {item['cancel_hit_rate']}, pending/other "
                     f"{item['pending_or_other_attempt_count']}")
    lines.extend(["", "## Event shadow", "",
                  f"Status: {events['status']}; windows: {events['window_count']}; decisions: "
                  f"{events.get('decision_count', 0)}"])
    for basis, item in events["by_basis"].items():
        lines.append(f"- {basis}: {item['status']} ({item['reason']}), {item['label_count']} "
                     f"h5 labels, {item['missing_mature_label_count']} missing mature, "
                     f"IC {item['ic']}, quintile spread {item['top_bottom_quintile_spread']}")
    lines.extend(["", "## P8 evaluation rule", "",
                  f"Status: {p8['status']}; sessions: {p8['completed_session_count']}; "
                  f"round trips: {p8['completed_round_trip_count']}", "",
                  "## Trial-count register", "", f"Versions evaluated: {trials['version_count']}",
                  ""])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=DEFAULT_DB)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--p15-output", type=Path, default=DEFAULT_P15_OUTPUT)
    parser.add_argument("--contamination", type=Path, default=DEFAULT_CONTAMINATION)
    args = parser.parse_args(argv)
    generated_at = datetime.now(timezone.utc)
    con = db.connect(args.database)
    try:
        with db.transaction(con):
            init_schema(con)
        registered = p15_evaluation.registration_sha256()
        with db.transaction(con):
            p15_evaluation.publish_pending_look_anchors(con, registered)
        try:
            with db.transaction(con):
                validate_p15_evidence(con, generated_at)
                p15_evaluation.primary(
                    con, generated_at, persist_looks=True,
                    registration_sha=registered,
                )
        except EvaluationError as exc:
            print(json.dumps({
                "status": "evidence-validation-failed",
                "reason": str(exc),
            }, sort_keys=True))
            return VALIDATION_EXIT_STATUS
        with db.transaction(con):
            p15_evaluation.publish_pending_look_anchors(con, registered)
    finally:
        con.close()
    con = db.connect(args.database, read_only=True, wait_s=0)
    try:
        try:
            report = build_report(con, generated_at=generated_at,
                                  contamination_path=args.contamination)
        except EvaluationError as exc:
            print(json.dumps({
                "status": "evidence-validation-failed",
                "reason": str(exc),
            }, sort_keys=True))
            return VALIDATION_EXIT_STATUS
    finally:
        con.close()
    resources.write_text_atomic(args.output, json.dumps(report, indent=2, sort_keys=True) + "\n")
    resources.write_text_atomic(args.p15_output, p15_markdown(report))
    print(json.dumps({"status": "complete", "output": str(args.output),
                      "p15_output": str(args.p15_output),
                      "trace_count": report["coverage"]["trace_count"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
