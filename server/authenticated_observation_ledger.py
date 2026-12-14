"""Shared hash-chained replay-protection ledger for authenticated evidence."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

import duckdb

from engine.lib.provenance import canonical_sha256
from engine.lib.util import table_exists

from .json_utils import loads_object

SCHEMA_VERSION = 1
MAX_OBSERVATIONS = 4_096
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ObservationLedgerSpec:
    table: str
    error_type: type[ValueError]
    label_prefix: str
    columns: tuple[tuple[str, str], ...]
    unique_fields: tuple[str, ...]
    observation_fields: frozenset[str]
    non_column_observation_fields: frozenset[str]
    id_field: str
    secondary_hash_fields: tuple[str, str]
    source_field: str
    policy_id_field: str
    policy_version_field: str
    identity_field: str
    artifact_col: str
    artifact_hash_field: str
    artifact_doc_label: str
    policy_doc_label: str
    envelope_doc_label: str
    verification_doc_label: str
    observation_doc_label: str
    auth_time_label: str
    record_time_label: str
    latest_record_time_label: str
    observation_status: str
    approve_decision: str
    reject_decision: str
    allowed_decisions: frozenset[str]
    identifier_labels: tuple[tuple[str, str], ...]
    extra_observation_flags: tuple[tuple[str, object], ...]
    extra_history_flags: tuple[tuple[str, object], ...]
    extra_status_flags: tuple[tuple[str, object], ...]
    policy_from_payload: Callable[[dict], object]
    envelope_from_payload: Callable[[dict], object]
    artifact_from_payload: Callable[[dict], dict]
    verify_verification: Callable[..., dict]
    check_identifier: Callable[[object, str], object]
    domain_errors: tuple[type[Exception], ...]


def canonical_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def require_hash(
    error_type: type[ValueError],
    value: object,
    label: str,
    *,
    nullable: bool = False,
) -> str | None:
    if nullable and value is None:
        return None
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise error_type(f"{label} is invalid")
    return value


def format_utc(error_type: type[ValueError], value: object, label: str) -> str:
    if (
        not isinstance(value, datetime)
        or value.utcoffset() is None
        or value.utcoffset().total_seconds() != 0
    ):
        raise error_type(f"{label} must be UTC")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_utc(error_type: type[ValueError], value: object, label: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise error_type(f"{label} is invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise error_type(f"{label} is invalid") from exc
    if format_utc(error_type, parsed, label) != value:
        raise error_type(f"{label} is invalid")
    return parsed


def schema_state(spec: ObservationLedgerSpec, con: duckdb.DuckDBPyConnection) -> str:
    if not table_exists(con, spec.table):
        return "missing"
    actual = tuple(
        (row[0], row[1]) for row in con.execute(f"DESCRIBE {spec.table}").fetchall()
    )
    if actual != spec.columns:
        raise spec.error_type(f"{spec.label_prefix} observation schema is invalid")
    return "pass"


def init_schema(spec: ObservationLedgerSpec, con: duckdb.DuckDBPyConnection) -> None:
    unique_cols = set(spec.unique_fields) | {"observation_sha256"}
    col_defs = []
    for name, col_type in spec.columns:
        if name == "observation_sequence":
            col_defs.append(f"{name} {col_type} PRIMARY KEY")
        elif name == "prior_observation_sha256":
            col_defs.append(f"{name} {col_type}")
        elif name in unique_cols:
            col_defs.append(f"{name} {col_type} UNIQUE NOT NULL")
        else:
            col_defs.append(f"{name} {col_type} NOT NULL")
    con.execute(f"CREATE TABLE IF NOT EXISTS {spec.table} ({', '.join(col_defs)})")
    schema_state(spec, con)


def stored_document(spec: ObservationLedgerSpec, value: object, label: str) -> dict:
    if not isinstance(value, str):
        raise spec.error_type(f"stored {label} is invalid")
    try:
        parsed = loads_object(value)
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise spec.error_type(f"stored {label} is invalid") from exc
    if value != canonical_json(parsed):
        raise spec.error_type(f"stored {label} is invalid")
    return parsed


def capture_rows(
    spec: ObservationLedgerSpec, con: duckdb.DuckDBPyConnection
) -> tuple[str, tuple[tuple[object, ...], ...]]:
    if schema_state(spec, con) == "missing":
        return "missing", ()
    rows = tuple(
        tuple(row)
        for row in con.execute(
            f"SELECT {', '.join(name for name, _type in spec.columns)} "
            f"FROM {spec.table} ORDER BY observation_sequence LIMIT ?",
            [MAX_OBSERVATIONS + 1],
        ).fetchall()
    )
    if len(rows) > MAX_OBSERVATIONS:
        raise spec.error_type(
            f"{spec.label_prefix} observation count exceeds the verification bound"
        )
    return "present", rows


def build_observation_payload(
    spec: ObservationLedgerSpec,
    verification: dict,
    *,
    sequence: int,
    recorded_at: str,
    prior_sha256: str | None,
    policy_payload: dict,
    envelope_payload: dict,
    artifact: dict,
) -> dict:
    h1, h2 = spec.secondary_hash_fields
    return {
        "schema_version": SCHEMA_VERSION,
        "observation_sequence": sequence,
        "status": spec.observation_status,
        spec.id_field: verification[spec.id_field],
        "envelope_sha256": verification["envelope_sha256"],
        h1: verification[h1],
        h2: verification[h2],
        "decision": verification["decision"],
        spec.source_field: verification[spec.source_field],
        spec.policy_id_field: verification[spec.policy_id_field],
        spec.policy_version_field: verification[spec.policy_version_field],
        spec.identity_field: verification[spec.identity_field],
        "authenticator_algorithm": verification["authenticator_algorithm"],
        "selected_policy_sha256": verification["selected_policy_sha256"],
        "signing_payload_sha256": verification["signing_payload_sha256"],
        "authenticated_at": verification["observed_at"],
        "recorded_at": recorded_at,
        "prior_observation_sha256": prior_sha256,
        "policy_payload_sha256": canonical_sha256(policy_payload),
        "envelope_payload_sha256": canonical_sha256(envelope_payload),
        spec.artifact_hash_field: canonical_sha256(artifact),
        "verification_sha256": verification["verification_sha256"],
        "authenticated_evidence_replay_protection": True,
        **dict(spec.extra_observation_flags),
        "paper_order_route": "absent",
        "submission_authority": "none",
    }


def verify_observation_payload(spec: ObservationLedgerSpec, value: object) -> dict:
    err_msg = f"stored {spec.label_prefix} observation is invalid"
    if not isinstance(value, dict) or set(value) != spec.observation_fields:
        raise spec.error_type(err_msg)
    h1, h2 = spec.secondary_hash_fields
    try:
        for field in (
            "envelope_sha256",
            h1,
            h2,
            "selected_policy_sha256",
            "signing_payload_sha256",
            "prior_observation_sha256",
            "policy_payload_sha256",
            "envelope_payload_sha256",
            spec.artifact_hash_field,
            "verification_sha256",
        ):
            require_hash(
                spec.error_type,
                value[field],
                field,
                nullable=field == "prior_observation_sha256",
            )
        parse_utc(spec.error_type, value["authenticated_at"], spec.auth_time_label)
        parse_utc(spec.error_type, value["recorded_at"], spec.record_time_label)
    except (KeyError, TypeError, ValueError) as exc:
        raise spec.error_type(err_msg) from exc
    if (
        type(value["schema_version"]) is not int
        or value["schema_version"] != SCHEMA_VERSION
        or isinstance(value["observation_sequence"], bool)
        or not isinstance(value["observation_sequence"], int)
        or value["observation_sequence"] < 1
        or value["status"] != spec.observation_status
        or value["decision"] not in spec.allowed_decisions
        or value["authenticated_evidence_replay_protection"] is not True
        or any(value[k] is not expected for k, expected in spec.extra_observation_flags)
        or value["paper_order_route"] != "absent"
        or value["submission_authority"] != "none"
    ):
        raise spec.error_type(err_msg)
    for field, label in spec.identifier_labels:
        spec.check_identifier(value[field], label)
    return dict(value)


def verified_events(
    spec: ObservationLedgerSpec,
    con: duckdb.DuckDBPyConnection,
    rows: tuple[tuple[object, ...], ...] | None = None,
) -> list[dict]:
    err_msg = f"stored {spec.label_prefix} observation is invalid"
    rows = capture_rows(spec, con)[1] if rows is None else rows
    events: list[dict] = []
    seen = {field: set() for field in spec.unique_fields}
    prior_sha256 = None
    prior_recorded_at = None
    for expected_sequence, row in enumerate(rows, 1):
        stored = dict(zip((name for name, _type in spec.columns), row, strict=True))
        policy_payload = stored_document(spec, stored["policy_payload"], spec.policy_doc_label)
        envelope_payload = stored_document(spec, stored["envelope_payload"], spec.envelope_doc_label)
        artifact_payload = stored_document(spec, stored[spec.artifact_col], spec.artifact_doc_label)
        verification_payload = stored_document(
            spec, stored["verification_payload"], spec.verification_doc_label
        )
        observation_payload = stored_document(
            spec, stored["observation_payload"], spec.observation_doc_label
        )
        try:
            policy = spec.policy_from_payload(policy_payload)
            envelope = spec.envelope_from_payload(envelope_payload)
            artifact = spec.artifact_from_payload(artifact_payload)
            verification = spec.verify_verification(
                verification_payload, policy=policy, envelope=envelope, artifact=artifact
            )
            observation = verify_observation_payload(spec, observation_payload)
            authenticated_at = parse_utc(
                spec.error_type, observation["authenticated_at"], spec.auth_time_label
            )
            recorded_at = parse_utc(
                spec.error_type, observation["recorded_at"], spec.record_time_label
            )
        except (*spec.domain_errors, spec.error_type, KeyError, TypeError, ValueError) as exc:
            raise spec.error_type(err_msg) from exc
        row_payload = {
            field: stored[field]
            for field in spec.observation_fields
            if field not in spec.non_column_observation_fields
        }
        expected_row_payload = {field: observation[field] for field in row_payload}
        duplicates = any(observation[field] in seen[field] for field in spec.unique_fields)
        if (
            observation["observation_sequence"] != expected_sequence
            or observation["prior_observation_sha256"] != prior_sha256
            or authenticated_at > recorded_at
            or (prior_recorded_at is not None and recorded_at < prior_recorded_at)
            or duplicates
            or observation["policy_payload_sha256"] != policy.sha256()
            or observation["envelope_payload_sha256"] != envelope.sha256()
            or observation[spec.artifact_hash_field] != canonical_sha256(artifact)
            or observation["verification_sha256"] != verification["verification_sha256"]
            or row_payload != expected_row_payload
            or stored["verification_sha256"] != verification["verification_sha256"]
            or stored["observation_sha256"] != canonical_sha256(observation)
        ):
            raise spec.error_type(err_msg)
        events.append({**observation, "observation_sha256": stored["observation_sha256"]})
        for field in spec.unique_fields:
            seen[field].add(observation[field])
        prior_sha256 = stored["observation_sha256"]
        prior_recorded_at = recorded_at
    return events


def verify_complete_history(
    spec: ObservationLedgerSpec,
    con: duckdb.DuckDBPyConnection,
    *,
    trusted_observation_count: int,
    trusted_latest_observation_sha256: str | None,
    capture_rows_fn=None,
    verified_events_fn=None,
) -> dict:
    if (
        isinstance(trusted_observation_count, bool)
        or not isinstance(trusted_observation_count, int)
        or not 0 <= trusted_observation_count <= MAX_OBSERVATIONS
    ):
        raise spec.error_type(f"trusted {spec.label_prefix} observation count is invalid")
    trusted_latest_observation_sha256 = require_hash(
        spec.error_type,
        trusted_latest_observation_sha256,
        f"trusted latest {spec.label_prefix} observation identity",
        nullable=trusted_observation_count == 0,
    )
    if (
        (trusted_observation_count == 0 and trusted_latest_observation_sha256 is not None)
        or (trusted_observation_count > 0 and trusted_latest_observation_sha256 is None)
    ):
        raise spec.error_type(
            f"trusted {spec.label_prefix} observation count and head are inconsistent"
        )
    cap = capture_rows_fn if capture_rows_fn is not None else (lambda c: capture_rows(spec, c))
    ver = verified_events_fn if verified_events_fn is not None else (lambda c, r=None: verified_events(spec, c, r))
    try:
        first = cap(con)
        events = ver(con, first[1])
        second = cap(con)
    except duckdb.Error as exc:
        raise spec.error_type(f"{spec.label_prefix} observation ledger is unreadable") from exc
    if first != second:
        raise spec.error_type(
            f"{spec.label_prefix} observation ledger changed during verification"
        )
    actual_head = None if not events else events[-1]["observation_sha256"]
    if len(events) != trusted_observation_count or actual_head != trusted_latest_observation_sha256:
        raise spec.error_type(
            f"{spec.label_prefix} observation ledger does not match the trusted head"
        )
    body = {
        "schema_version": SCHEMA_VERSION,
        "status": "complete_history_verified_non_authorizing",
        "trusted_observation_count": trusted_observation_count,
        "trusted_latest_observation_sha256": trusted_latest_observation_sha256,
        "approve_observation_count": sum(
            event["decision"] == spec.approve_decision for event in events
        ),
        "reject_observation_count": sum(
            event["decision"] == spec.reject_decision for event in events
        ),
        "latest_recorded_at": None if not events else events[-1]["recorded_at"],
        "independent_head_required": True,
        **dict(spec.extra_history_flags),
        "paper_order_route": "absent",
        "submission_authority": "none",
    }
    return {**body, "history_evidence_sha256": canonical_sha256(body)}


def ledger_status(spec: ObservationLedgerSpec, con: duckdb.DuckDBPyConnection) -> dict:
    events = verified_events(spec, con)
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "initialized" if schema_state(spec, con) == "pass" else "not_initialized",
        "observation_count": len(events),
        "approve_observation_count": sum(
            event["decision"] == spec.approve_decision for event in events
        ),
        "reject_observation_count": sum(
            event["decision"] == spec.reject_decision for event in events
        ),
        "latest_recorded_at": None if not events else events[-1]["recorded_at"],
        "latest_observation_sha256": (
            None if not events else events[-1]["observation_sha256"]
        ),
        "authenticated_evidence_replay_protection_implemented": True,
        **dict(spec.extra_status_flags),
        "paper_order_route": "absent",
        "submission_authority": "none",
    }


def find_exact_replay(
    spec: ObservationLedgerSpec,
    events: list[dict],
    candidate: dict,
    *,
    envelope,
    policy,
    artifact: dict,
) -> dict | None:
    matching = [
        event for event in events
        if any(event[field] == candidate[field] for field in spec.unique_fields)
    ]
    if not matching:
        return None
    event = matching[0] if len(matching) == 1 else None
    exact = (
        event is not None
        and all(event[field] == candidate[field] for field in spec.unique_fields)
        and event["decision"] == envelope.decision
        and event["selected_policy_sha256"] == policy.sha256()
        and event["policy_payload_sha256"] == canonical_sha256(policy.payload())
        and event["envelope_payload_sha256"] == canonical_sha256(envelope.payload())
        and event[spec.artifact_hash_field] == canonical_sha256(artifact)
    )
    if not exact:
        raise spec.error_type(f"{spec.label_prefix} identity conflicts with retained evidence")
    return event


def append_verified_observation(
    spec: ObservationLedgerSpec,
    con: duckdb.DuckDBPyConnection,
    events: list[dict],
    *,
    verified: dict,
    recorded: str,
    policy_payload: dict,
    envelope_payload: dict,
    artifact: dict,
    verified_events_fn=None,
) -> dict:
    authenticated_at = parse_utc(spec.error_type, verified["observed_at"], spec.auth_time_label)
    recorded_value = parse_utc(spec.error_type, recorded, spec.record_time_label)
    if recorded_value < authenticated_at:
        raise spec.error_type(f"{spec.record_time_label.replace(' time', '')} precedes authentication")
    if events and recorded_value < parse_utc(
        spec.error_type, events[-1]["recorded_at"], spec.latest_record_time_label
    ):
        raise spec.error_type(
            f"{spec.record_time_label} precedes the latest observation"
        )
    observation = build_observation_payload(
        spec,
        verified,
        sequence=len(events) + 1,
        recorded_at=recorded,
        prior_sha256=None if not events else events[-1]["observation_sha256"],
        policy_payload=policy_payload,
        envelope_payload=envelope_payload,
        artifact=artifact,
    )
    observation_sha256 = canonical_sha256(observation)
    documents = {
        "policy_payload": canonical_json(policy_payload),
        "envelope_payload": canonical_json(envelope_payload),
        spec.artifact_col: canonical_json(artifact),
        "verification_payload": canonical_json(verified),
        "observation_payload": canonical_json(observation),
    }
    con.execute(
        f"INSERT INTO {spec.table} VALUES ({', '.join('?' for _ in spec.columns)})",
        [
            documents[name]
            if name in documents
            else observation_sha256
            if name == "observation_sha256"
            else observation.get(name)
            for name, _type in spec.columns
        ],
    )
    retained = verified_events_fn(con) if verified_events_fn is not None else verified_events(spec, con)
    if retained[-1]["observation_sha256"] != observation_sha256:
        raise spec.error_type(
            f"{spec.label_prefix} observation failed post-write verification"
        )
    return {**observation, "observation_sha256": observation_sha256}
