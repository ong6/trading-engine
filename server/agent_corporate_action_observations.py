"""Append-only normalized corporate-action observations for agent decisions."""

from __future__ import annotations

import math
from datetime import date, datetime, timezone

import duckdb

from engine.lib import db as engine_db

from . import agent_observation_common as _common

SOURCE_NAME = _common.SOURCE_NAME
SOURCE_ADAPTER = "yfinance.actions"
SOURCE_ADAPTER_VERSION = "corporate_actions_v1"
OBSERVATION_SCHEMA_VERSION = _common.OBSERVATION_SCHEMA_VERSION
KINDS = frozenset({"dividend", "split"})
CLASSIFICATIONS = _common.CLASSIFICATIONS


class ObservationError(ValueError):
    """A corporate-action row cannot be retained as an immutable observation."""


def _utc(value: datetime, field: str) -> datetime:
    return _common.utc_datetime(ObservationError, value, field)


def _timestamp(value: datetime) -> str:
    return _common.iso_timestamp(ObservationError, value)


def init_schema(con: duckdb.DuckDBPyConnection) -> None:
    """Create the append-only ledger without changing `corporate_actions`."""
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_corporate_action_observations (
            id                          BIGINT PRIMARY KEY,
            schema_version              INTEGER NOT NULL,
            ticker                      VARCHAR NOT NULL,
            ex_date                     DATE NOT NULL,
            kind                        VARCHAR NOT NULL,
            value                       DOUBLE NOT NULL,
            source                      VARCHAR NOT NULL,
            source_fetched_at           TIMESTAMP NOT NULL,
            observed_at                 TIMESTAMP NOT NULL,
            source_adapter              VARCHAR NOT NULL,
            source_adapter_version      VARCHAR NOT NULL,
            source_library_version      VARCHAR NOT NULL,
            normalized_sha256           VARCHAR NOT NULL,
            value_sha256                VARCHAR NOT NULL,
            observation_sequence        INTEGER NOT NULL,
            value_revision              INTEGER NOT NULL,
            classification              VARCHAR NOT NULL,
            previous_observation_sha256 VARCHAR,
            observation_sha256          VARCHAR NOT NULL UNIQUE,
            UNIQUE (ticker, ex_date, kind, observation_sequence)
        )
        """
    )


def _normalized(row: tuple, *, observed_at: datetime) -> tuple[dict, dict, datetime]:
    ticker, ex_date, kind, value, source, fetched_at = row
    if (
        not isinstance(ticker, str)
        or not ticker
        or ticker != ticker.upper()
        or len(ticker) > 32
        or not ticker.isprintable()
        or type(ex_date) is not date
        or kind not in KINDS
        or source != SOURCE_NAME
        or isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ObservationError("corporate-action observation is invalid")
    source_fetched_at = _utc(fetched_at, "source fetched_at")
    if source_fetched_at.date() < ex_date:
        raise ObservationError("corporate-action ingestion precedes ex-date")
    if _utc(observed_at, "observation time") < source_fetched_at:
        raise ObservationError("corporate-action observation precedes source ingestion")
    normalized = {
        "ticker": ticker,
        "ex_date": ex_date.isoformat(),
        "kind": kind,
        "value": float(value),
        "source": source,
        "latest_ingested_at": _timestamp(source_fetched_at),
    }
    value_record = {
        key: normalized[key] for key in ("ticker", "ex_date", "kind", "value", "source")
    }
    return normalized, value_record, source_fetched_at


_SPEC = _common.NormalizedLedgerSpec(
    table="agent_corporate_action_observations",
    error_type=ObservationError,
    source_adapter=SOURCE_ADAPTER,
    source_adapter_version=SOURCE_ADAPTER_VERSION,
    key_columns=("ticker", "ex_date", "kind"),
    value_columns=("value",),
    date_column="ex_date",
    duplicate_error="capture contains a duplicate action key",
    backward_error="corporate-action ingestion moved backward",
    invalid_identity_error="stored corporate-action observation identity is invalid",
    invalid_ledger_error="stored corporate-action observation ledger is invalid",
    invalid_classification_error="stored corporate-action classification is invalid",
    invalid_scope_error="strategy corporate-action scope is invalid",
    normalizer=_normalized,
    identity_key_fields=lambda r: {"ticker": r[0], "ex_date": r[1].isoformat(), "kind": r[2]},
    row_key=lambda r: (r[0], r[1], r[2]),
)


def _capture_rows(
    con: duckdb.DuckDBPyConnection, rows: list[tuple], *, observed_at: datetime
) -> dict:
    return _common.capture_rows(_SPEC, con, rows, observed_at=observed_at)


def capture_strategy_scope(
    con: duckdb.DuckDBPyConnection,
    strategy_id: str,
    market_date: date,
    *,
    observed_at: datetime | None = None,
) -> dict:
    """Capture actions that can enter one registered strategy context."""
    if type(market_date) is not date:
        raise ObservationError("market date is invalid")
    tickers, required = _common.strategy_scope(
        ObservationError, strategy_id, _SPEC.invalid_scope_error
    )
    source_exists = con.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name = 'corporate_actions'"
    ).fetchone()
    starts = []
    rows = []
    for ticker in tickers:
        row = con.execute(
            "SELECT MIN(date) FROM (SELECT date FROM prices "
            "WHERE ticker = ? AND date <= ? ORDER BY date DESC LIMIT ?)",
            [ticker, market_date, required],
        ).fetchone()
        if row is None or row[0] is None:
            continue
        starts.append(row[0])
        if source_exists is not None:
            rows.extend(
                con.execute(
                    "SELECT ticker, ex_date, kind, value, source, fetched_at "
                    "FROM corporate_actions WHERE ticker = ? "
                    "AND ex_date >= ? AND ex_date <= ? ORDER BY ex_date, kind",
                    [ticker, row[0], market_date],
                ).fetchall()
            )
    start = min(starts) if starts else market_date
    captured_at = observed_at or datetime.now(timezone.utc)
    init_schema(con)
    with engine_db.transaction(con):
        result = _common.capture_rows(_SPEC, con, rows, observed_at=captured_at)
    return {
        "schema_version": OBSERVATION_SCHEMA_VERSION,
        "strategy_id": strategy_id,
        "market_date": market_date.isoformat(),
        "scope_start_date": start.isoformat(),
        "required_tickers": tickers,
        "observed_at": _timestamp(captured_at),
        **result,
    }


def observation_for_action_row(
    con: duckdb.DuckDBPyConnection, row: tuple
) -> dict | None:
    """Return and verify the latest immutable observation matching one cache row."""
    return _common.observation_for_row(_SPEC, con, row)


def _kind_counts(con: duckdb.DuckDBPyConnection) -> dict:
    kinds = {name: 0 for name in sorted(KINDS)}
    for kind, count in con.execute(
        "SELECT kind, COUNT(*) FROM agent_corporate_action_observations GROUP BY kind"
    ).fetchall():
        if kind not in KINDS:
            raise ObservationError("stored corporate-action kind is invalid")
        kinds[kind] = int(count)
    return {"kind_counts": kinds}


def status(con: duckdb.DuckDBPyConnection) -> dict:
    """Return bounded ledger coverage without exposing action rows."""
    return _common.ledger_status(
        _SPEC,
        con,
        first_date_key="first_ex_date",
        last_date_key="last_ex_date",
        extra_empty={"kind_counts": {name: 0 for name in sorted(KINDS)}},
        extra_populated=_kind_counts,
    )


def main(argv: list[str] | None = None) -> int:
    return _common.run_cli(
        __doc__,
        error_type=ObservationError,
        capture_fn=capture_strategy_scope,
        status_fn=status,
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
