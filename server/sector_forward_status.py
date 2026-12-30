"""Fail-closed API projection for prospective sector-momentum evidence."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb

from engine import forward_review as forward_monitor

from .forward_contracts import (
    evaluation_clock,
    fail_closed_status,
    finite_metric,
    reconcile_monitor_payload,
    valid_nonnegative_int,
    validate_monitor_registration,
    validate_monitor_runtime,
    validate_report_envelope,
)
from .json_utils import load_object
from .status_validation import iso_date

_PROTECTED_KEYS = (
    "schema_version",
    "status",
    "paper_only",
    "automatic_action",
    "candidate",
    "control",
    "criterion",
    "frozen_runtime",
    "observation",
    "metrics",
    "checks",
)


def _validate_observation(
    payload: dict,
    latest_date: date | None,
    con=None,
) -> tuple[date, date, int, bool]:
    result_status = payload["status"]
    observation = payload["observation"]
    ledger_sha256 = observation["forward_ledger_sha256"]
    if not isinstance(ledger_sha256, str) or len(ledger_sha256) != 64:
        raise ValueError("forward ledger hash is invalid")
    as_of = iso_date(observation["as_of"], "forward as_of must be YYYY-MM-DD")
    eligible_after = iso_date(
        observation["eligible_after"], "forward eligible_after must be YYYY-MM-DD"
    )
    shared_sessions = observation["shared_sessions_available"]
    window_sessions = observation["shared_sessions_in_window"]
    mature = observation["mature"]
    # Before the clock starts, the producer displays one retained baseline mark.
    if not (
        valid_nonnegative_int(shared_sessions)
        and valid_nonnegative_int(window_sessions)
        and 1 <= window_sessions <= max(1, shared_sessions)
        and isinstance(mature, bool)
    ):
        raise ValueError("invalid forward observation counts")
    clock = evaluation_clock(
        observation, con,
        (forward_monitor.CANDIDATE_ID, forward_monitor.CONTROL_ID),
        forward_monitor.OBSERVATION_START,
    )
    if (shared_sessions == 0) != (as_of < clock):
        raise ValueError("forward shared sessions do not match the evaluation clock")
    expected_eligible_after = forward_monitor._plus_months(clock, forward_monitor.WINDOW_MONTHS)
    if eligible_after != expected_eligible_after:
        raise ValueError("forward eligibility date does not match frozen experiment")
    derived_mature = (
        as_of >= eligible_after and window_sessions >= forward_monitor.MIN_SHARED_SESSIONS
    )
    if mature != derived_mature or (result_status == "ACCUMULATING") == mature:
        raise ValueError("forward status is inconsistent with maturity")
    if latest_date is not None and as_of != latest_date:
        raise ValueError("forward report is stale relative to latest prices")
    return as_of, eligible_after, shared_sessions, mature


def _validated_projection(
    path: Path,
    latest_date: date | None,
    con: duckdb.DuckDBPyConnection | None,
) -> dict:
    payload = load_object(path)
    validate_report_envelope(
        payload, frozenset({"ACCUMULATING", "CONTINUE", "REVIEW-KILL"}), "sector"
    )
    validate_monitor_registration(
        payload, forward_monitor, "forward report registration does not match frozen experiment"
    )
    frozen = validate_monitor_runtime(
        payload,
        forward_monitor,
        "forward report runtime does not match frozen experiment",
        extra_expected={
            "baseline_state": forward_monitor.EXPECTED_BASELINE_STATE,
            "baseline_state_sha256": forward_monitor.EXPECTED_BASELINE_STATE_SHA256,
        },
    )
    _validate_observation(payload, latest_date, con)
    payload = reconcile_monitor_payload(
        payload, latest_date, con, forward_monitor,
        "forward report does not match live frozen evaluation",
        protected_keys=_PROTECTED_KEYS,
    )
    as_of, eligible_after, shared_sessions, mature = _validate_observation(payload, latest_date, con)
    metrics = payload["metrics"]
    return {
        "status": payload["status"],
        "paper_only": True,
        "automatic_action": "none",
        "report_schema_version": payload["schema_version"],
        "runtime_contract_version": frozen["runtime_contract_version"],
        "runtime_contract_sha256": frozen["runtime_contract_sha256"],
        "as_of": as_of.isoformat(),
        "eligible_after": eligible_after.isoformat(),
        "shared_sessions": shared_sessions,
        "minimum_shared_sessions": forward_monitor.MIN_SHARED_SESSIONS,
        "mature": mature,
        "excess_return": finite_metric(metrics, "excess_return", "forward metrics must be finite"),
        "drawdown_improvement": finite_metric(
            metrics, "drawdown_improvement", "forward metrics must be finite"
        ),
    }


def status(
    path: Path,
    latest_date: date | None = None,
    con: duckdb.DuckDBPyConnection | None = None,
) -> dict:
    """Project prospective sector-momentum evidence or fail closed."""
    return fail_closed_status(path, _validated_projection, latest_date, con)
