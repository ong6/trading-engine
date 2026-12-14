"""Fail-closed API projection for prospective cross-sectional momentum evidence."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb

from engine import xs_forward_review as xs_forward_monitor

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


def _signal_boundary_frozen(payload: dict) -> bool:
    if payload["status"] == "WAITING":
        return payload["observation"]["signal_boundary_frozen"]
    boundary = payload["frozen_runtime"].get("signal_boundary")
    if not isinstance(boundary, dict) or not boundary:
        raise ValueError("XS accrued observations require a frozen signal boundary")
    if payload["observation"].get("signal_boundary_frozen", True) is not True:
        raise ValueError("XS signal boundary flag contradicts the frozen boundary")
    return True


def _validate_observation(payload: dict, latest_date: date | None, con=None) -> dict:
    result_status = payload["status"]
    observation = payload["observation"]
    paired_months = observation["paired_complete_months"]
    shared_sessions = observation["shared_sessions"]
    mature = observation["mature"]
    boundary_frozen = _signal_boundary_frozen(payload)
    eligible_after = iso_date(
        observation["eligible_after"], "XS eligible_after must be YYYY-MM-DD"
    )
    if not (
        valid_nonnegative_int(paired_months)
        and valid_nonnegative_int(shared_sessions)
        and isinstance(mature, bool)
        and isinstance(boundary_frozen, bool)
    ):
        raise ValueError("invalid XS forward observation counts")
    clock = evaluation_clock(
        observation, con,
        (xs_forward_monitor.CANDIDATE_ID, xs_forward_monitor.CONTROL_ID),
        xs_forward_monitor.OBSERVATION_START,
    )
    expected_eligible_after = xs_forward_monitor._plus_months(clock, xs_forward_monitor.WINDOW_MONTHS)
    if eligible_after != expected_eligible_after:
        raise ValueError("XS forward eligibility date does not match frozen experiment")
    if result_status == "WAITING":
        if mature or paired_months or shared_sessions or "as_of" in observation:
            raise ValueError("XS waiting status has accrued observations")
        return observation
    as_of = iso_date(observation["as_of"], "XS as_of must be YYYY-MM-DD")
    if shared_sessions == 0 and as_of >= clock:
        raise ValueError("XS accrued clock has no shared sessions")
    derived_mature = (
        shared_sessions > 0
        and as_of >= eligible_after
        and paired_months >= xs_forward_monitor.MIN_PAIRED_MONTHS
    )
    if (
        mature != derived_mature
        or (result_status == "ACCUMULATING" and mature)
        or (result_status in {"PASS-FORWARD", "INCONCLUSIVE"} and not mature)
    ):
        raise ValueError("XS forward status is inconsistent with maturity")
    if latest_date is not None and as_of != latest_date:
        raise ValueError("XS forward report is stale relative to latest prices")
    return observation


def _validated_projection(
    path: Path,
    latest_date: date | None,
    con: duckdb.DuckDBPyConnection | None,
) -> dict:
    payload = load_object(path)
    validate_report_envelope(
        payload,
        frozenset({"WAITING", "ACCUMULATING", "PASS-FORWARD", "INCONCLUSIVE", "REVIEW-KILL"}),
        "XS",
    )
    validate_monitor_registration(
        payload, xs_forward_monitor, "XS forward registration does not match frozen experiment"
    )
    frozen = validate_monitor_runtime(
        payload,
        xs_forward_monitor,
        "XS forward runtime does not match frozen experiment",
        extra_expected={"signal_date": xs_forward_monitor.SIGNAL_DATE.isoformat()},
    )
    _validate_observation(payload, latest_date, con)
    payload = reconcile_monitor_payload(
        payload, latest_date, con, xs_forward_monitor,
        "XS forward report does not match live frozen evaluation",
        pass_prior=True,
    )
    observation = payload["observation"]
    projected = {
        "status": payload["status"],
        "paper_only": True,
        "automatic_action": "none",
        "report_schema_version": payload["schema_version"],
        "runtime_contract_version": frozen["runtime_contract_version"],
        "runtime_contract_sha256": frozen["runtime_contract_sha256"],
        "signal_date": observation["signal_date"],
        "observation_start": observation["observation_start"],
        "eligible_after": observation["eligible_after"],
        "signal_boundary_frozen": _signal_boundary_frozen(payload),
        "shared_sessions": observation["shared_sessions"],
        "paired_complete_months": observation["paired_complete_months"],
        "minimum_paired_months": xs_forward_monitor.MIN_PAIRED_MONTHS,
        "mature": observation["mature"],
    }
    if "as_of" in observation:
        projected["as_of"] = observation["as_of"]
        projected["cumulative_excess"] = finite_metric(
            payload["metrics"],
            "cumulative_excess",
            "XS forward metrics must be finite",
        )
    return projected


def status(
    path: Path,
    latest_date: date | None = None,
    con: duckdb.DuckDBPyConnection | None = None,
) -> dict:
    """Project prospective stock-momentum evidence or fail closed."""
    return fail_closed_status(path, _validated_projection, latest_date, con)
