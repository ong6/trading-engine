"""Point-in-time stock-universe research admission gate."""

import duckdb

from .read_model_utils import require_public_nonempty_string
from .readiness_common import (
    assess_dated_coverage,
    require_exact_fields,
    validate_dated_coverage,
    validate_input_schema_status,
)

MIN_SHARED_DATES = 756  # about three trading years
MIN_CALENDAR_DAYS = 1095
MIN_NAMES_PER_DATE = 1_000
REQUIRED_INPUTS = {
    "universe_snapshot": {"snapshot_date": {"DATE"}, "ticker": {"VARCHAR"}},
    "screen_results": {"run_date": {"DATE"}, "ticker": {"VARCHAR"}},
}
PUBLIC_FIELDS = frozenset(
    {
        "input_status",
        "missing_tables",
        "missing_columns",
        "incompatible_columns",
        "status",
        "observed_shared_dates",
        "first_date",
        "last_date",
        "minimum_observed_names_per_date",
        "qualifying_shared_dates",
        "qualifying_first_date",
        "qualifying_last_date",
        "qualifying_calendar_span_days",
        "minimum_shared_dates",
        "minimum_calendar_span_days",
        "minimum_names_per_date",
        "breadth_rule",
        "limitation",
    }
)
_COVERAGE_SQL = (
    "WITH shared AS ("
    "  SELECT u.snapshot_date AS date, COUNT(DISTINCT u.ticker) AS n_names "
    "  FROM universe_snapshot u JOIN screen_results s "
    "    ON s.run_date = u.snapshot_date AND s.ticker = u.ticker "
    "  GROUP BY u.snapshot_date"
    ") SELECT COUNT(*), MIN(date), MAX(date), MIN(n_names), "
    "SUM(CASE WHEN n_names >= ? THEN 1 ELSE 0 END), "
    "MIN(CASE WHEN n_names >= ? THEN date END), "
    "MAX(CASE WHEN n_names >= ? THEN date END) FROM shared"
)


def validate(payload: dict) -> None:
    require_exact_fields(payload, PUBLIC_FIELDS, "stock-readiness")
    validate_input_schema_status(payload, REQUIRED_INPUTS)
    validate_dated_coverage(
        payload,
        observed_field="observed_shared_dates",
        qualifying_field="qualifying_shared_dates",
        observed_breadth_field="minimum_observed_names_per_date",
        minimum_field="minimum_shared_dates",
        minimum_breadth_field="minimum_names_per_date",
    )
    if payload["breadth_rule"] != "same_date_ticker_intersection":
        raise ValueError("stock-readiness breadth rule is invalid")
    require_public_nonempty_string(payload["limitation"], "stock-readiness limitation")


def assess(con: duckdb.DuckDBPyConnection) -> dict:
    return assess_dated_coverage(
        con,
        required_inputs=REQUIRED_INPUTS,
        coverage_sql=_COVERAGE_SQL,
        minimum_periods=MIN_SHARED_DATES,
        minimum_span_days=MIN_CALENDAR_DAYS,
        minimum_breadth=MIN_NAMES_PER_DATE,
        observed_field="observed_shared_dates",
        qualifying_field="qualifying_shared_dates",
        observed_breadth_field="minimum_observed_names_per_date",
        minimum_field="minimum_shared_dates",
        minimum_breadth_field="minimum_names_per_date",
        extra_fields={
            "breadth_rule": "same_date_ticker_intersection",
            "limitation": (
                "Historical stock selection is survivor-biased until this gate is met or an "
                "independent timestamped membership history is supplied."
            ),
        },
        validator=validate,
    )
