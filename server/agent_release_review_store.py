"""Durable replay protection for authenticated release-review evidence.

This store records only results already verified by
``agent_release_readiness.verify_review``. It re-inspects the current release
before authentication, retains exact canonical evidence, and globally
hash-chains observations. It never grants release or execution authority.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import duckdb

from engine.lib import db as engine_db
from engine.lib.provenance import canonical_sha256
from engine.lib.settings import REPO_ROOT

from . import agent_release_readiness
from . import authenticated_observation_ledger as _ledger

SCHEMA_VERSION = _ledger.SCHEMA_VERSION
TABLE = "agent_release_review_observations"
MAX_OBSERVATIONS = _ledger.MAX_OBSERVATIONS
_COLUMNS = (
    ("observation_sequence", "BIGINT"),
    ("review_id", "VARCHAR"),
    ("envelope_sha256", "VARCHAR"),
    ("manifest_sha256", "VARCHAR"),
    ("release_readiness_sha256", "VARCHAR"),
    ("decision", "VARCHAR"),
    ("review_source_id", "VARCHAR"),
    ("reviewer_policy_id", "VARCHAR"),
    ("reviewer_policy_version", "VARCHAR"),
    ("reviewer_identity", "VARCHAR"),
    ("authenticator_algorithm", "VARCHAR"),
    ("selected_policy_sha256", "VARCHAR"),
    ("signing_payload_sha256", "VARCHAR"),
    ("authenticated_at", "VARCHAR"),
    ("recorded_at", "VARCHAR"),
    ("prior_observation_sha256", "VARCHAR"),
    ("policy_payload", "VARCHAR"),
    ("envelope_payload", "VARCHAR"),
    ("release_readiness_payload", "VARCHAR"),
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
        "review_id",
        "manifest_sha256",
        "release_readiness_sha256",
        "git_commit",
        "git_tree",
        "review_source_id",
        "reviewer_policy_id",
        "reviewer_policy_version",
        "reviewer_identity",
        "authenticator_algorithm",
        "selected_policy_sha256",
        "envelope_sha256",
        "signing_payload_sha256",
        "observed_at",
        "manifest_eligibility_verified",
        "authenticator_verified",
        "reviewed_release",
        "persistence_implemented",
        "readiness_integration_implemented",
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
        "review_id",
        "envelope_sha256",
        "manifest_sha256",
        "release_readiness_sha256",
        "decision",
        "review_source_id",
        "reviewer_policy_id",
        "reviewer_policy_version",
        "reviewer_identity",
        "authenticator_algorithm",
        "selected_policy_sha256",
        "signing_payload_sha256",
        "authenticated_at",
        "recorded_at",
        "prior_observation_sha256",
        "policy_payload_sha256",
        "envelope_payload_sha256",
        "release_readiness_payload_sha256",
        "verification_sha256",
        "authenticated_evidence_replay_protection",
        "production_readiness_integration_implemented",
        "reviewed_release_gate_passed",
        "paper_order_route",
        "submission_authority",
    }
)
_UNIQUE_FIELDS = (
    "review_id",
    "envelope_sha256",
    "manifest_sha256",
    "release_readiness_sha256",
)


class ReleaseReviewStoreError(ValueError):
    """Authenticated release-review evidence cannot be safely retained."""


def _verification(
    value: object,
    *,
    policy: agent_release_readiness.ReleaseReviewPolicy,
    envelope: agent_release_readiness.ReleaseReviewEnvelope,
    artifact: dict,
) -> dict:
    if not isinstance(value, dict) or set(value) != _VERIFICATION_FIELDS:
        raise ReleaseReviewStoreError("authenticated release review evidence is invalid")
    body = {k: v for k, v in value.items() if k != "verification_sha256"}
    _ledger.parse_utc(ReleaseReviewStoreError, value["observed_at"], "release authentication time")
    reviewed = envelope.decision == "approve_release"
    if (
        type(value["schema_version"]) is not int
        or value["schema_version"] != agent_release_readiness.REVIEW_VERIFICATION_SCHEMA_VERSION
        or value["status"] != (
            "reviewed_release_design_evidence"
            if reviewed
            else "release_rejected_design_evidence"
        )
        or value["decision"] != envelope.decision
        or value["review_id"] != envelope.review_id
        or value["manifest_sha256"] != artifact["manifest_sha256"]
        or value["release_readiness_sha256"] != artifact["release_readiness_sha256"]
        or value["git_commit"] != artifact["git_commit"]
        or value["git_tree"] != artifact["git_tree"]
        or value["review_source_id"] != envelope.review_source_id
        or value["reviewer_policy_id"] != envelope.reviewer_policy_id
        or value["reviewer_policy_version"] != envelope.reviewer_policy_version
        or value["reviewer_identity"] != envelope.reviewer_identity
        or value["authenticator_algorithm"] != envelope.authenticator_algorithm
        or value["selected_policy_sha256"] != policy.sha256()
        or value["envelope_sha256"] != envelope.sha256()
        or value["signing_payload_sha256"] != canonical_sha256(envelope.signing_payload())
        or value["manifest_eligibility_verified"] is not True
        or value["authenticator_verified"] is not True
        or value["reviewed_release"] is not reviewed
        or value["persistence_implemented"] is not False
        or value["readiness_integration_implemented"] is not False
        or value["paper_order_route"] != "absent"
        or value["submission_authority"] != "none"
        or value["verification_sha256"] != canonical_sha256(body)
    ):
        raise ReleaseReviewStoreError("authenticated release review evidence is invalid")
    return dict(value)


_SPEC = _ledger.ObservationLedgerSpec(
    table=TABLE,
    error_type=ReleaseReviewStoreError,
    label_prefix="release review",
    columns=_COLUMNS,
    unique_fields=_UNIQUE_FIELDS,
    observation_fields=_OBSERVATION_FIELDS,
    non_column_observation_fields=frozenset(
        {
            "schema_version",
            "status",
            "policy_payload_sha256",
            "envelope_payload_sha256",
            "release_readiness_payload_sha256",
            "authenticated_evidence_replay_protection",
            "production_readiness_integration_implemented",
            "reviewed_release_gate_passed",
            "paper_order_route",
            "submission_authority",
        }
    ),
    id_field="review_id",
    secondary_hash_fields=("manifest_sha256", "release_readiness_sha256"),
    source_field="review_source_id",
    policy_id_field="reviewer_policy_id",
    policy_version_field="reviewer_policy_version",
    identity_field="reviewer_identity",
    artifact_col="release_readiness_payload",
    artifact_hash_field="release_readiness_payload_sha256",
    artifact_doc_label="release readiness",
    policy_doc_label="release review policy",
    envelope_doc_label="release review envelope",
    verification_doc_label="release review verification",
    observation_doc_label="release review observation",
    auth_time_label="release authentication time",
    record_time_label="release review record time",
    latest_record_time_label="latest release review record time",
    observation_status="authenticated_release_review_observed_non_authorizing",
    approve_decision="approve_release",
    reject_decision="reject_release",
    allowed_decisions=frozenset({"approve_release", "reject_release"}),
    identifier_labels=(
        ("review_id", "release review identifier"),
        ("review_source_id", "release review source"),
        ("reviewer_policy_id", "release reviewer policy"),
        ("reviewer_policy_version", "release reviewer policy version"),
        ("reviewer_identity", "release reviewer identity"),
        ("authenticator_algorithm", "release authenticator algorithm"),
    ),
    extra_observation_flags=(
        ("production_readiness_integration_implemented", False),
        ("reviewed_release_gate_passed", False),
    ),
    extra_history_flags=(
        ("review_selection_implemented", False),
        ("trust_source_loader_implemented", False),
        ("production_readiness_integration_implemented", False),
        ("reviewed_release_gate_passed", False),
    ),
    extra_status_flags=(
        ("production_readiness_integration_implemented", False),
        ("trust_source_loader_implemented", False),
        ("reviewed_release_gate_passed", False),
    ),
    policy_from_payload=agent_release_readiness.policy_from_payload,
    envelope_from_payload=agent_release_readiness.envelope_from_payload,
    artifact_from_payload=agent_release_readiness.verify_projection,
    verify_verification=_verification,
    check_identifier=agent_release_readiness._identifier,
    domain_errors=(agent_release_readiness.ReleaseReadinessError,),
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
    """Create only the non-authorizing release-review evidence ledger."""
    _ledger.init_schema(
        _SPEC,
        con,
        """
        CREATE TABLE IF NOT EXISTS agent_release_review_observations (
            observation_sequence BIGINT PRIMARY KEY,
            review_id VARCHAR UNIQUE NOT NULL,
            envelope_sha256 VARCHAR UNIQUE NOT NULL,
            manifest_sha256 VARCHAR UNIQUE NOT NULL,
            release_readiness_sha256 VARCHAR UNIQUE NOT NULL,
            decision VARCHAR NOT NULL,
            review_source_id VARCHAR NOT NULL,
            reviewer_policy_id VARCHAR NOT NULL,
            reviewer_policy_version VARCHAR NOT NULL,
            reviewer_identity VARCHAR NOT NULL,
            authenticator_algorithm VARCHAR NOT NULL,
            selected_policy_sha256 VARCHAR NOT NULL,
            signing_payload_sha256 VARCHAR NOT NULL,
            authenticated_at VARCHAR NOT NULL,
            recorded_at VARCHAR NOT NULL,
            prior_observation_sha256 VARCHAR,
            policy_payload VARCHAR NOT NULL,
            envelope_payload VARCHAR NOT NULL,
            release_readiness_payload VARCHAR NOT NULL,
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
    """Return bounded verified replay-protection status without review bytes."""
    return _ledger.ledger_status(_SPEC, con)


def record_authenticated_review(
    con: duckdb.DuckDBPyConnection,
    envelope: agent_release_readiness.ReleaseReviewEnvelope,
    policy: agent_release_readiness.ReleaseReviewPolicy,
    *,
    trusted_release_readiness_sha256: str,
    selected_policy_sha256: str,
    authenticator_verifier: agent_release_readiness.AuthenticatorVerifier,
    observed_at: datetime,
    recorded_at: datetime,
    repo_root: Path = REPO_ROOT,
    database: Path | None = None,
    manifest_builder: agent_release_readiness.ManifestBuilder = (
        agent_release_readiness.release_manifest.build_manifest
    ),
) -> dict:
    """Re-inspect, authenticate, and append one non-authorizing observation."""
    recorded = _ledger.format_utc(ReleaseReviewStoreError, recorded_at, "release review record time")
    try:
        with engine_db.transaction(con):
            if not isinstance(policy, agent_release_readiness.ReleaseReviewPolicy):
                raise TypeError("policy must be a ReleaseReviewPolicy")
            if not isinstance(envelope, agent_release_readiness.ReleaseReviewEnvelope):
                raise TypeError("envelope must be a ReleaseReviewEnvelope")
            if selected_policy_sha256 != policy.sha256():
                raise ReleaseReviewStoreError(
                    "reviewer policy does not match the selected policy identity"
                )
            trusted = _ledger.require_hash(
                ReleaseReviewStoreError,
                trusted_release_readiness_sha256,
                "trusted release readiness identity",
            )
            readiness = agent_release_readiness.inspect(
                repo_root=repo_root,
                database=database,
                manifest_builder=manifest_builder,
                database_connection=con,
            )
            if (
                readiness["status"] != "eligible_awaiting_explicit_review"
                or readiness["release_readiness_sha256"] != trusted
            ):
                raise ReleaseReviewStoreError(
                    "current release does not match trusted review evidence"
                )
            if _ledger.schema_state(_SPEC, con) != "pass":
                raise ReleaseReviewStoreError(
                    "release review observation ledger is not initialized"
                )
            events = _verified_events(con)
            policy_payload = policy.payload()
            envelope_payload = envelope.payload()
            candidate = {
                "review_id": envelope.review_id,
                "envelope_sha256": envelope.sha256(),
                "manifest_sha256": readiness["manifest_sha256"],
                "release_readiness_sha256": readiness["release_readiness_sha256"],
            }
            replay = _ledger.find_exact_replay(
                _SPEC, events, candidate, envelope=envelope, policy=policy, artifact=readiness
            )
            if replay is not None:
                return replay
            verification = agent_release_readiness.verify_review(
                readiness,
                envelope,
                policy,
                trusted_release_readiness_sha256=trusted,
                selected_policy_sha256=selected_policy_sha256,
                authenticator_verifier=authenticator_verifier,
                observed_at=observed_at,
            )
            verified = _verification(
                verification, policy=policy, envelope=envelope, artifact=readiness
            )
            return _ledger.append_verified_observation(
                _SPEC,
                con,
                events,
                verified=verified,
                recorded=recorded,
                policy_payload=policy_payload,
                envelope_payload=envelope_payload,
                artifact=readiness,
                verified_events_fn=_verified_events,
            )
    except agent_release_readiness.ReleaseReadinessError as exc:
        raise ReleaseReviewStoreError(str(exc)) from exc
