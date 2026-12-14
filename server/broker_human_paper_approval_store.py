"""Durable replay protection for authenticated human paper-decision evidence.

The ledger records only decisions that pass the retained-evidence and detached
authenticator composition in :mod:`broker_human_paper_approval`. It retains the
exact policy, envelope, review packet, and verification result; globally
sequences and hash-chains observations; and rejects reuse of an approval,
envelope, packet, or request identity for different evidence.

This is not authority consumption. An authenticated ``approve_exact_intent``
observation still grants no approval, creates no route, and cannot submit.
"""

from __future__ import annotations

from datetime import datetime

import duckdb

from engine.lib import db as engine_db
from engine.lib.provenance import canonical_sha256

from . import authenticated_observation_ledger as _ledger
from . import broker_human_paper_approval, broker_human_paper_review

SCHEMA_VERSION = _ledger.SCHEMA_VERSION
TABLE = "broker_human_paper_approval_observations"
MAX_OBSERVATIONS = _ledger.MAX_OBSERVATIONS
_COLUMNS = (
    ("observation_sequence", "BIGINT"),
    ("approval_id", "VARCHAR"),
    ("envelope_sha256", "VARCHAR"),
    ("review_request_sha256", "VARCHAR"),
    ("request_sha256", "VARCHAR"),
    ("decision", "VARCHAR"),
    ("approval_source_id", "VARCHAR"),
    ("signer_policy_id", "VARCHAR"),
    ("signer_policy_version", "VARCHAR"),
    ("signer_identity", "VARCHAR"),
    ("authenticator_algorithm", "VARCHAR"),
    ("selected_policy_sha256", "VARCHAR"),
    ("signing_payload_sha256", "VARCHAR"),
    ("authenticated_at", "VARCHAR"),
    ("recorded_at", "VARCHAR"),
    ("prior_observation_sha256", "VARCHAR"),
    ("policy_payload", "VARCHAR"),
    ("envelope_payload", "VARCHAR"),
    ("review_packet_payload", "VARCHAR"),
    ("verification_payload", "VARCHAR"),
    ("verification_sha256", "VARCHAR"),
    ("observation_payload", "VARCHAR"),
    ("observation_sha256", "VARCHAR"),
)
_VERIFICATION_FIELDS = frozenset(
    {
        "schema_version",
        "status",
        "decision",
        "approval_id",
        "approval_source_id",
        "signer_policy_id",
        "signer_policy_version",
        "signer_identity",
        "authenticator_algorithm",
        "review_request_sha256",
        "request_sha256",
        "envelope_sha256",
        "signing_payload_sha256",
        "selected_policy_sha256",
        "observed_at",
        "packet_integrity_verified",
        "retained_evidence_revalidated",
        "authenticator_verified",
        "policy_scope_verified",
        "trust_source_loader_implemented",
        "one_use_enforcement_implemented",
        "human_order_approval_granted",
        "persistence_implemented",
        "paper_order_route",
        "submission_authority",
        "verification_sha256",
    }
)
_OBSERVATION_FIELDS = frozenset(
    {
        "schema_version",
        "observation_sequence",
        "status",
        "approval_id",
        "envelope_sha256",
        "review_request_sha256",
        "request_sha256",
        "decision",
        "approval_source_id",
        "signer_policy_id",
        "signer_policy_version",
        "signer_identity",
        "authenticator_algorithm",
        "selected_policy_sha256",
        "signing_payload_sha256",
        "authenticated_at",
        "recorded_at",
        "prior_observation_sha256",
        "policy_payload_sha256",
        "envelope_payload_sha256",
        "review_packet_payload_sha256",
        "verification_sha256",
        "authenticated_evidence_replay_protection",
        "production_authority_consumption_implemented",
        "human_order_approval_granted",
        "paper_order_route",
        "submission_authority",
    }
)
_UNIQUE_FIELDS = (
    "approval_id",
    "envelope_sha256",
    "review_request_sha256",
    "request_sha256",
)


class HumanPaperApprovalStoreError(ValueError):
    """Authenticated approval evidence cannot be safely retained or verified."""


def _verification(
    value: object,
    *,
    policy: broker_human_paper_approval.HumanApprovalPolicy,
    envelope: broker_human_paper_approval.HumanApprovalEnvelope,
    artifact: dict,
) -> dict:
    if not isinstance(value, dict) or set(value) != _VERIFICATION_FIELDS:
        raise HumanPaperApprovalStoreError("authenticated human paper decision evidence is invalid")
    body = {k: v for k, v in value.items() if k != "verification_sha256"}
    _ledger.parse_utc(
        HumanPaperApprovalStoreError, value["observed_at"], "authentication observation time"
    )
    if (
        type(value["schema_version"]) is not int
        or value["schema_version"] != broker_human_paper_approval.VERIFICATION_SCHEMA_VERSION
        or value["status"] != "authenticated_decision_design_evidence"
        or value["decision"] != envelope.decision
        or value["approval_id"] != envelope.approval_id
        or value["approval_source_id"] != envelope.approval_source_id
        or value["signer_policy_id"] != envelope.signer_policy_id
        or value["signer_policy_version"] != envelope.signer_policy_version
        or value["signer_identity"] != envelope.signer_identity
        or value["authenticator_algorithm"] != envelope.authenticator_algorithm
        or value["review_request_sha256"] != artifact["review_request_sha256"]
        or value["request_sha256"] != artifact["request_sha256"]
        or value["envelope_sha256"] != envelope.sha256()
        or value["signing_payload_sha256"] != canonical_sha256(envelope.signing_payload())
        or value["selected_policy_sha256"] != policy.sha256()
        or value["packet_integrity_verified"] is not True
        or value["retained_evidence_revalidated"] is not True
        or value["authenticator_verified"] is not True
        or value["policy_scope_verified"] is not True
        or value["trust_source_loader_implemented"] is not False
        or value["one_use_enforcement_implemented"] is not False
        or value["human_order_approval_granted"] is not False
        or value["persistence_implemented"] is not False
        or value["paper_order_route"] != "absent"
        or value["submission_authority"] != "none"
        or value["verification_sha256"] != canonical_sha256(body)
    ):
        raise HumanPaperApprovalStoreError("authenticated human paper decision evidence is invalid")
    return dict(value)


_SPEC = _ledger.ObservationLedgerSpec(
    table=TABLE,
    error_type=HumanPaperApprovalStoreError,
    label_prefix="human paper approval",
    columns=_COLUMNS,
    unique_fields=_UNIQUE_FIELDS,
    observation_fields=_OBSERVATION_FIELDS,
    non_column_observation_fields=frozenset(
        {
            "schema_version",
            "status",
            "policy_payload_sha256",
            "envelope_payload_sha256",
            "review_packet_payload_sha256",
            "authenticated_evidence_replay_protection",
            "production_authority_consumption_implemented",
            "human_order_approval_granted",
            "paper_order_route",
            "submission_authority",
        }
    ),
    id_field="approval_id",
    secondary_hash_fields=("review_request_sha256", "request_sha256"),
    source_field="approval_source_id",
    policy_id_field="signer_policy_id",
    policy_version_field="signer_policy_version",
    identity_field="signer_identity",
    artifact_col="review_packet_payload",
    artifact_hash_field="review_packet_payload_sha256",
    artifact_doc_label="review packet",
    policy_doc_label="signer policy",
    envelope_doc_label="approval envelope",
    verification_doc_label="authenticated decision verification",
    observation_doc_label="human paper approval observation",
    auth_time_label="authentication observation time",
    record_time_label="approval evidence record time",
    latest_record_time_label="latest approval evidence record time",
    observation_status="authenticated_decision_observed_non_authorizing",
    approve_decision="approve_exact_intent",
    reject_decision="reject",
    allowed_decisions=frozenset(broker_human_paper_approval.DECISIONS),
    identifier_labels=(
        ("approval_id", "approval identifier"),
        ("approval_source_id", "approval source identifier"),
        ("signer_policy_id", "signer policy identifier"),
        ("signer_policy_version", "signer policy version"),
        ("signer_identity", "signer identity"),
        ("authenticator_algorithm", "authenticator algorithm"),
    ),
    extra_observation_flags=(
        ("production_authority_consumption_implemented", False),
        ("human_order_approval_granted", False),
    ),
    extra_history_flags=(
        ("approval_selection_implemented", False),
        ("trust_source_loader_implemented", False),
        ("production_authority_consumption_implemented", False),
        ("human_order_approval_granted", False),
    ),
    extra_status_flags=(
        ("production_authority_consumption_implemented", False),
        ("trust_source_loader_implemented", False),
        ("human_order_approval_granted", False),
    ),
    policy_from_payload=broker_human_paper_approval.policy_from_payload,
    envelope_from_payload=broker_human_paper_approval.envelope_from_payload,
    artifact_from_payload=broker_human_paper_review.verify,
    verify_verification=_verification,
    check_identifier=broker_human_paper_approval._identifier,
    domain_errors=(
        broker_human_paper_approval.HumanPaperApprovalError,
        broker_human_paper_review.HumanPaperReviewError,
    ),
)


def _capture_rows(
    con: duckdb.DuckDBPyConnection,
) -> tuple[str, tuple[tuple[object, ...], ...]]:
    return _ledger.capture_rows(_SPEC, con)


def _verified_events(
    con: duckdb.DuckDBPyConnection,
    rows: tuple[tuple[object, ...], ...] | None = None,
) -> list[dict]:
    return _ledger.verified_events(_SPEC, con, rows)


def init_schema(con: duckdb.DuckDBPyConnection) -> None:
    """Create only the non-authorizing authenticated-evidence ledger."""
    _ledger.init_schema(
        _SPEC,
        con,
        """
        CREATE TABLE IF NOT EXISTS broker_human_paper_approval_observations (
            observation_sequence BIGINT PRIMARY KEY,
            approval_id VARCHAR UNIQUE NOT NULL,
            envelope_sha256 VARCHAR UNIQUE NOT NULL,
            review_request_sha256 VARCHAR UNIQUE NOT NULL,
            request_sha256 VARCHAR UNIQUE NOT NULL,
            decision VARCHAR NOT NULL,
            approval_source_id VARCHAR NOT NULL,
            signer_policy_id VARCHAR NOT NULL,
            signer_policy_version VARCHAR NOT NULL,
            signer_identity VARCHAR NOT NULL,
            authenticator_algorithm VARCHAR NOT NULL,
            selected_policy_sha256 VARCHAR NOT NULL,
            signing_payload_sha256 VARCHAR NOT NULL,
            authenticated_at VARCHAR NOT NULL,
            recorded_at VARCHAR NOT NULL,
            prior_observation_sha256 VARCHAR,
            policy_payload VARCHAR NOT NULL,
            envelope_payload VARCHAR NOT NULL,
            review_packet_payload VARCHAR NOT NULL,
            verification_payload VARCHAR NOT NULL,
            verification_sha256 VARCHAR NOT NULL,
            observation_payload VARCHAR NOT NULL,
            observation_sha256 VARCHAR NOT NULL UNIQUE
        )
        """,
    )


def verify_complete_history(
    con: duckdb.DuckDBPyConnection,
    *,
    trusted_observation_count: int,
    trusted_latest_observation_sha256: str | None,
) -> dict:
    """Verify the complete stable ledger against an independently trusted head."""
    return _ledger.verify_complete_history(
        _SPEC,
        con,
        trusted_observation_count=trusted_observation_count,
        trusted_latest_observation_sha256=trusted_latest_observation_sha256,
        capture_rows_fn=_capture_rows,
        verified_events_fn=_verified_events,
    )


def status(con: duckdb.DuckDBPyConnection) -> dict:
    """Return bounded verified replay-protection status without decision bytes."""
    return _ledger.ledger_status(_SPEC, con)


def record_retained_authenticated_decision(
    con: duckdb.DuckDBPyConnection,
    envelope: broker_human_paper_approval.HumanApprovalEnvelope,
    review_packet: object,
    policy: broker_human_paper_approval.HumanApprovalPolicy,
    *,
    selected_policy_sha256: str,
    authenticator_verifier: broker_human_paper_approval.AuthenticatorVerifier,
    observed_at: datetime,
    recorded_at: datetime,
) -> dict:
    """Authenticate retained evidence and append one non-authorizing observation."""
    recorded = _ledger.format_utc(
        HumanPaperApprovalStoreError, recorded_at, "approval evidence record time"
    )
    try:
        with engine_db.transaction(con):
            if not isinstance(policy, broker_human_paper_approval.HumanApprovalPolicy):
                raise TypeError("policy must be a HumanApprovalPolicy")
            if not isinstance(envelope, broker_human_paper_approval.HumanApprovalEnvelope):
                raise TypeError("envelope must be a HumanApprovalEnvelope")
            if selected_policy_sha256 != policy.sha256():
                raise HumanPaperApprovalStoreError(
                    "signer policy does not match the explicitly selected policy identity"
                )
            packet = broker_human_paper_review.verify(review_packet)
            if _ledger.schema_state(_SPEC, con) != "pass":
                raise HumanPaperApprovalStoreError(
                    "human paper approval observation ledger is not initialized"
                )
            events = _verified_events(con)
            policy_payload = policy.payload()
            envelope_payload = envelope.payload()
            candidate = {
                "approval_id": envelope.approval_id,
                "envelope_sha256": envelope.sha256(),
                "review_request_sha256": packet["review_request_sha256"],
                "request_sha256": packet["request_sha256"],
            }
            replay = _ledger.find_exact_replay(
                _SPEC, events, candidate, envelope=envelope, policy=policy, artifact=packet
            )
            if replay is not None:
                return replay
            verification = broker_human_paper_approval.verify_retained_authenticated_decision(
                con,
                envelope,
                review_packet,
                policy,
                selected_policy_sha256=selected_policy_sha256,
                authenticator_verifier=authenticator_verifier,
                observed_at=observed_at,
            )
            verified = _verification(
                verification, policy=policy, envelope=envelope, artifact=packet
            )
            return _ledger.append_verified_observation(
                _SPEC,
                con,
                events,
                verified=verified,
                recorded=recorded,
                policy_payload=policy_payload,
                envelope_payload=envelope_payload,
                artifact=packet,
                verified_events_fn=_verified_events,
            )
    except (
        broker_human_paper_approval.HumanPaperApprovalError,
        broker_human_paper_review.HumanPaperReviewError,
    ) as exc:
        raise HumanPaperApprovalStoreError(str(exc)) from exc
