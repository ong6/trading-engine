// Public composition contract for the operational and prospective status exposed by /meta.

import { isMetaAutomation } from "./meta-automation-contracts.js";
import {
  hasExactFields,
  hasOptional,
  isNullable,
  isOffsetIsoTimestamp,
} from "./meta-contract-utils.js";
import { isMetaCore } from "./meta-core-contracts.js";
import { isMetaEvidence } from "./meta-evidence-contracts.js";
import { isMetaExposure } from "./meta-exposure-contracts.js";
import { isMetaForwardEvidence } from "./meta-forward-contracts.js";
import { isMetaJobState } from "./meta-job-contracts.js";
import {
  isNonEmptyString,
  isNonnegativeInteger,
  isPositiveInteger,
} from "./response-contracts.js";

const GENERATION_STATUSES = new Set([
  "current",
  "pending",
  "stale",
  "not ready",
  "verification_failed",
]);
const GENERATION_REASONS = new Set([
  "verification_failed",
  "not_ready",
  "worker_stalled",
  "read_errors",
  "pending_timeout",
  "generation_stale",
]);
const GENERATION_FIELDS = [
  "generation_id",
  "as_of",
  "age_seconds",
  "budget_seconds",
  "stale",
  "pending_publication",
  "status",
  "reason",
  "pending_verification",
  "pending_generation_id",
  "pending_since",
  "pending_seconds",
  "pending_limit_seconds",
  "readiness_budget_seconds",
  "last_refresh_error",
  "refresh_error_first_at",
  "refresh_error_last_at",
  "refresh_error_generation_id",
  "refresh_retry_at",
  "heartbeat_at",
  "heartbeat_age_seconds",
  "heartbeat_limit_seconds",
  "recent_read_errors",
  "read_error_limit",
  "read_error_window_seconds",
];

function isMetaGeneration(generation) {
  return (
    hasExactFields(generation, GENERATION_FIELDS) &&
    isNonEmptyString(generation.generation_id) &&
    isOffsetIsoTimestamp(generation.as_of) &&
    isNonnegativeInteger(generation.age_seconds) &&
    isPositiveInteger(generation.budget_seconds) &&
    typeof generation.stale === "boolean" &&
    [null, true, false].includes(generation.pending_publication) &&
    GENERATION_STATUSES.has(generation.status) &&
    isNullable(generation.reason, (value) => GENERATION_REASONS.has(value)) &&
    typeof generation.pending_verification === "boolean" &&
    isNullable(generation.pending_generation_id, isNonEmptyString) &&
    isNullable(generation.pending_since, isOffsetIsoTimestamp) &&
    isNonnegativeInteger(generation.pending_seconds) &&
    isPositiveInteger(generation.pending_limit_seconds) &&
    isPositiveInteger(generation.readiness_budget_seconds) &&
    isNullable(generation.last_refresh_error, isNonEmptyString) &&
    isNullable(generation.refresh_error_first_at, isOffsetIsoTimestamp) &&
    isNullable(generation.refresh_error_last_at, isOffsetIsoTimestamp) &&
    isNullable(generation.refresh_error_generation_id, isNonEmptyString) &&
    isNullable(generation.refresh_retry_at, isOffsetIsoTimestamp) &&
    isNullable(generation.heartbeat_at, isOffsetIsoTimestamp) &&
    isNullable(generation.heartbeat_age_seconds, isNonnegativeInteger) &&
    isPositiveInteger(generation.heartbeat_limit_seconds) &&
    isNonnegativeInteger(generation.recent_read_errors) &&
    isPositiveInteger(generation.read_error_limit) &&
    isPositiveInteger(generation.read_error_window_seconds)
  );
}

const META_FIELDS = [
  "meta",
  "meta_file",
  "latest_prices_date",
  "freshness_days",
  "market_freshness",
  "price_verification",
  "full_price_verification",
  "queue",
  "nightly_evidence",
  "miner_evidence",
  "sweep_evidence",
  "liquidity_evidence",
  "stale_exposure",
  "price_quarantines",
  "price_quarantines_limit",
  "price_quarantines_matching_count",
  "price_quarantines_truncated",
  "scheduler",
  "friday_postflight",
  "source_control",
  "schedule_contract",
  "invariants",
  "nightly",
  "weekly_verify",
  "weekly_sweeps",
  "weekly_liquidity",
  "weekly_walkforward",
  "walkforward_evidence",
  "forward_review",
  "xs_forward_review",
  "e1_forward",
];

export function isMetaProjection(data) {
  return (
    hasExactFields(data, META_FIELDS, ["generation"]) &&
    hasOptional(data, "generation", (value) => isNullable(value, isMetaGeneration)) &&
    isMetaCore(data) &&
    isMetaJobState(data) &&
    isMetaAutomation(data) &&
    isMetaEvidence(data) &&
    isMetaExposure(data) &&
    isMetaForwardEvidence(data)
  );
}
