"""Point-in-time fundamentals research admission gate."""

import duckdb

from .read_model_utils import require_public_nonempty_string
from .readiness_common import (
    assess_dated_coverage,
    require_exact_fields,
    validate_dated_coverage,
    validate_input_schema_status,
)

MIN_SNAPSHOTS = 156  # about three years of weekly snapshots
MIN_CALENDAR_DAYS = 1095
MIN_NAMES_PER_SNAPSHOT = 1_000
REQUIRED_INPUTS = {
    "fundamentals": {
        "ticker": {"VARCHAR"},
        "as_of": {"DATE"},
        "quote_type": {"VARCHAR"},
        "market_cap": {"FLOAT", "DOUBLE", "DECIMAL"},
        "trailing_pe": {"FLOAT", "DOUBLE", "DECIMAL"},
        "price_to_book": {"FLOAT", "DOUBLE", "DECIMAL"},
        "ev_to_ebitda": {"FLOAT", "DOUBLE", "DECIMAL"},
    }
}
PUBLIC_FIELDS = frozenset(
    {
        "input_status",
        "missing_tables",
        "missing_columns",
        "incompatible_columns",
        "status",
        "observed_snapshots",
        "first_date",
        "last_date",
        "minimum_observed_names_per_snapshot",
        "qualifying_snapshots",
        "qualifying_first_date",
        "qualifying_last_date",
        "qualifying_calendar_span_days",
        "minimum_snapshots",
        "minimum_calendar_span_days",
        "minimum_names_per_snapshot",
        "numeric_rule",
        "usable_observation_rule",
        "limitation",
    }
)
_COVERAGE_SQL = (
    "WITH snapshots AS ("
    "  SELECT as_of, COUNT(DISTINCT ticker) AS n_names "
    "  FROM fundamentals "
    "  WHERE quote_type = 'EQUITY' "
    "    AND COALESCE(isfinite(market_cap) AND market_cap > 0, FALSE) "
    "    AND (COALESCE(isfinite(trailing_pe), FALSE) "
    "         OR COALESCE(isfinite(price_to_book), FALSE) "
    "         OR COALESCE(isfinite(ev_to_ebitda), FALSE)) "
    "  GROUP BY as_of"
    ") SELECT COUNT(*), MIN(as_of), MAX(as_of), MIN(n_names), "
    "SUM(CASE WHEN n_names >= ? THEN 1 ELSE 0 END), "
    "MIN(CASE WHEN n_names >= ? THEN as_of END), "
    "MAX(CASE WHEN n_names >= ? THEN as_of END) FROM snapshots"
)


def validate(payload: dict) -> None:
    require_exact_fields(payload, PUBLIC_FIELDS, "fundamentals-readiness")
    validate_input_schema_status(payload, REQUIRED_INPUTS)
    validate_dated_coverage(
        payload,
        observed_field="observed_snapshots",
        qualifying_field="qualifying_snapshots",
        observed_breadth_field="minimum_observed_names_per_snapshot",
        minimum_field="minimum_snapshots",
        minimum_breadth_field="minimum_names_per_snapshot",
    )
    if payload["numeric_rule"] != "finite_positive_market_cap_and_finite_valuation":
        raise ValueError("fundamentals-readiness numeric rule is invalid")
    require_public_nonempty_string(
        payload["usable_observation_rule"], "fundamentals-readiness observation rule"
    )
    require_public_nonempty_string(payload["limitation"], "fundamentals-readiness limitation")


def assess(con: duckdb.DuckDBPyConnection) -> dict:
    return assess_dated_coverage(
        con,
        required_inputs=REQUIRED_INPUTS,
        coverage_sql=_COVERAGE_SQL,
        minimum_periods=MIN_SNAPSHOTS,
        minimum_span_days=MIN_CALENDAR_DAYS,
        minimum_breadth=MIN_NAMES_PER_SNAPSHOT,
        observed_field="observed_snapshots",
        qualifying_field="qualifying_snapshots",
        observed_breadth_field="minimum_observed_names_per_snapshot",
        minimum_field="minimum_snapshots",
        minimum_breadth_field="minimum_names_per_snapshot",
        extra_fields={
            "numeric_rule": "finite_positive_market_cap_and_finite_valuation",
            "usable_observation_rule": (
            "quote_type=EQUITY, finite positive market_cap, and at least one finite "
            "trailing_pe/price_to_book/ev_to_ebitda value; finite negative ratios remain valid"
        ),
            "limitation": (
            "Current fundamentals must not be joined backward into historical prices; "
            "publication-time snapshots or an independent point-in-time source are required."
        ),
        },
        validator=validate,
    )
