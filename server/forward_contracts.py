"""Shared primitives for fail-closed prospective-monitor API projections."""

from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path

import duckdb

from engine.lib.provenance import canonical_sha256
from sim import book_breaks

from .status_validation import iso_date


def invalid_status() -> dict:
    return {"status": "INVALID", "paper_only": True, "automatic_action": "none"}


def validate_report_envelope(
    payload: dict,
    allowed_statuses: frozenset[str],
    label: str,
) -> str:
    if payload["schema_version"] != 2:
        raise ValueError(f"unsupported {label} forward report schema")
    status = payload["status"]
    if status not in allowed_statuses:
        raise ValueError(f"unexpected {label} forward status: {status!r}")
    if payload["paper_only"] is not True or payload["automatic_action"] != "none":
        raise ValueError(f"{label} forward report violated paper-only/no-action invariant")
    return status


def require_expected_fields(actual: dict, expected: dict, message: str) -> None:
    if any(actual[key] != value for key, value in expected.items()):
        raise ValueError(message)


def validate_pair_registration(
    payload: dict,
    expected_candidate: dict,
    expected_control: dict,
    message: str,
) -> None:
    require_expected_fields(payload["candidate"], expected_candidate, message)
    require_expected_fields(payload["control"], expected_control, message)


def valid_nonnegative_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def evaluation_clock(observation: dict, con, portfolio_ids: tuple[str, str], inception: date) -> date:
    """Validate reported break metadata against the store's comparison clock."""
    fields = ("evaluation_clock_start", "cost_break_session", "pre_break_shared_sessions")
    if not any(field in observation for field in fields):
        return inception
    clock = iso_date(observation["evaluation_clock_start"], "invalid evaluation clock")
    if not valid_nonnegative_int(observation["pre_break_shared_sessions"]):
        raise ValueError("invalid retained session count")
    authoritative = (
        inception if con is None else book_breaks.evaluation_start(con, portfolio_ids, inception)
    )
    if clock != authoritative or observation["cost_break_session"] != (
        clock.isoformat() if clock > inception else None
    ):
        raise ValueError("forward evaluation clock does not match recorded cost break")
    return clock


def finite_metric(metrics: dict, key: str, message: str) -> int | float:
    value = metrics[key]
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(message)
    return value


def validate_monitor_registration(payload: dict, monitor, message: str) -> None:
    common = {
        "initial_cash": monitor.EXPECTED_INITIAL_CASH,
        "execution_profile": monitor.EXPECTED_EXECUTION_PROFILE,
    }
    candidate = {
        "portfolio_id": monitor.CANDIDATE_ID,
        "config_sha256": monitor.EXPECTED_CONFIG_SHA256[monitor.CANDIDATE_ID],
        **common,
    }
    control = {
        "portfolio_id": monitor.CONTROL_ID,
        "config_sha256": monitor.EXPECTED_CONFIG_SHA256[monitor.CONTROL_ID],
        **common,
    }
    validate_pair_registration(payload, candidate, control, message)


def validate_monitor_runtime(
    payload: dict, monitor, message: str, *, extra_expected: dict | None = None
) -> dict:
    frozen = payload["frozen_runtime"]
    expected = {
        "observation_start": monitor.OBSERVATION_START.isoformat(),
        "fill_model": monitor.EXPECTED_FILL_MODEL_VERSION,
        "execution_profile_sha256": monitor.EXPECTED_PROFILE_SHA256,
        "runtime_contract_version": monitor.RUNTIME_CONTRACT_VERSION,
        "runtime_contract_sha256": monitor.EXPECTED_RUNTIME_CONTRACT_SHA256,
        "superseded_runtime_contract_sha256": monitor.SUPERSEDED_RUNTIME_CONTRACT_SHA256,
        "runtime_contract_migration": monitor.RUNTIME_CONTRACT_MIGRATION,
        **(extra_expected or {}),
    }
    require_expected_fields(frozen, expected, message)
    if monitor._runtime_contract_sha256() != monitor.EXPECTED_RUNTIME_CONTRACT_SHA256:
        raise ValueError(message)
    return frozen


def reconcile_monitor_payload(
    payload: dict,
    latest_date: date | None,
    con: duckdb.DuckDBPyConnection | None,
    monitor,
    message: str,
    *,
    pass_prior: bool = False,
    protected_keys: tuple[str, ...] | None = None,
) -> dict:
    if con is None:
        return payload
    if latest_date is None:
        raise ValueError("latest live price date is unavailable")
    authoritative = (
        monitor.evaluate(con, prior_result=payload) if pass_prior else monitor.evaluate(con)
    )
    if protected_keys is not None:
        reported = {key: payload[key] for key in protected_keys}
        live_payload = json.loads(json.dumps({key: authoritative[key] for key in protected_keys}, default=str))
    else:
        reported = payload
        live_payload = json.loads(json.dumps(authoritative, default=str))
    if canonical_sha256(reported) != canonical_sha256(live_payload):
        raise ValueError(message)
    return live_payload


def fail_closed_status(path: Path, projector, latest_date: date | None, con) -> dict:
    if not path.exists():
        return invalid_status()
    try:
        return projector(path, latest_date, con)
    except (OSError, KeyError, TypeError, ValueError, RecursionError, duckdb.Error):
        return invalid_status()
