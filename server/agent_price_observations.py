"""Append-only normalized daily-price observations for agent decisions."""

from __future__ import annotations

import math
import sys
from datetime import date, datetime, timezone

import duckdb

from engine.lib import db as engine_db
from engine.lib.data_quality import provisional_open_fault

from . import agent_observation_common as _common

SOURCE_NAME = _common.SOURCE_NAME
SOURCE_ADAPTER = "yfinance.download"
SOURCE_ADAPTER_VERSION = "auto_adjust_false_v1"
OBSERVATION_SCHEMA_VERSION = _common.OBSERVATION_SCHEMA_VERSION
CLASSIFICATIONS = _common.CLASSIFICATIONS


class ObservationError(ValueError):
    """A price row cannot be retained as an immutable normalized observation."""


class InconsistentPriceError(ObservationError):
    """A provider bar's OHLC values contradict each other (e.g. open below low).

    The provider row is malformed, not the capture: the row is skipped and reported, and a
    later consistent refetch is captured normally."""


def _utc(value: datetime, field: str) -> datetime:
    return _common.utc_datetime(ObservationError, value, field)


def _timestamp(value: datetime) -> str:
    return _common.iso_timestamp(ObservationError, value)


def init_schema(con: duckdb.DuckDBPyConnection) -> None:
    """Create the append-only observation ledger without changing `prices`."""
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_daily_price_observations (
            id                          BIGINT PRIMARY KEY,
            schema_version              INTEGER NOT NULL,
            ticker                      VARCHAR NOT NULL,
            market_date                 DATE NOT NULL,
            open                        DOUBLE NOT NULL,
            high                        DOUBLE NOT NULL,
            low                         DOUBLE NOT NULL,
            close                       DOUBLE NOT NULL,
            volume                      BIGINT NOT NULL,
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
            UNIQUE (ticker, market_date, observation_sequence)
        )
        """
    )


def _number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ObservationError(f"price {field} is invalid")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise ObservationError(f"price {field} is not positive and finite")
    return result


def _volume(value: object) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
        or not float(value).is_integer()
    ):
        raise ObservationError("price volume is invalid")
    return int(value)


def _normalized(row: tuple, *, observed_at: datetime) -> tuple[dict, dict, datetime]:
    ticker, market_date, open_price, high, low, close, volume, source, fetched_at = row
    if (
        not isinstance(ticker, str)
        or not ticker
        or ticker != ticker.upper()
        or len(ticker) > 32
        or not ticker.isprintable()
        or type(market_date) is not date
        or source != SOURCE_NAME
    ):
        raise ObservationError("price observation identity is invalid")
    source_fetched_at = _utc(fetched_at, "source fetched_at")
    if source_fetched_at.date() < market_date:
        raise ObservationError("price source ingestion precedes market date")
    if _utc(observed_at, "observation time") < source_fetched_at:
        raise ObservationError("price observation precedes source ingestion")
    open_value = _number(open_price, "open")
    high_value = _number(high, "high")
    low_value = _number(low, "low")
    close_value = _number(close, "close")
    volume_value = _volume(volume)
    if low_value > min(open_value, high_value, close_value) or high_value < max(
        open_value, low_value, close_value
    ):
        raise InconsistentPriceError("price OHLC values are inconsistent")
    normalized = {
        "ticker": ticker,
        "market_date": market_date.isoformat(),
        "open": open_value,
        "high": high_value,
        "low": low_value,
        "close": close_value,
        "volume": volume_value,
        "source": source,
        "latest_ingested_at": _timestamp(source_fetched_at),
    }
    value = {
        key: normalized[key]
        for key in ("ticker", "market_date", "open", "high", "low", "close", "volume", "source")
    }
    return normalized, value, source_fetched_at


def _skip_provisional(row: tuple, exc: Exception) -> dict | None:
    if not isinstance(exc, InconsistentPriceError):
        return None
    if not provisional_open_fault(row[1], row[2], row[3], row[4], row[8]):
        return None
    return {
        "ticker": row[0],
        "market_date": row[1].isoformat(),
        "reason": "provisional_open_fault",
    }


_SPEC = _common.NormalizedLedgerSpec(
    table="agent_daily_price_observations",
    error_type=ObservationError,
    source_adapter=SOURCE_ADAPTER,
    source_adapter_version=SOURCE_ADAPTER_VERSION,
    key_columns=("ticker", "market_date"),
    value_columns=("open", "high", "low", "close", "volume"),
    date_column="market_date",
    duplicate_error="price capture contains a duplicate ticker/date",
    backward_error="price source ingestion moved backward",
    invalid_identity_error="stored price observation identity is invalid",
    invalid_ledger_error="stored price observation ledger is invalid",
    invalid_classification_error="stored price observation classification is invalid",
    invalid_scope_error="strategy price scope is invalid",
    normalizer=_normalized,
    identity_key_fields=lambda r: {"ticker": r[0], "market_date": r[1].isoformat()},
    row_key=lambda r: (r[0], r[1]),
    skip_handler=_skip_provisional,
)


def _capture_rows(
    con: duckdb.DuckDBPyConnection, rows: list[tuple], *, observed_at: datetime
) -> dict:
    return _common.capture_rows(
        _SPEC, con, rows, observed_at=observed_at, include_skipped=True
    )


def capture_strategy_scope(
    con: duckdb.DuckDBPyConnection,
    strategy_id: str,
    market_date: date,
    *,
    observed_at: datetime | None = None,
) -> dict:
    """Capture exactly the price history that can enter one strategy context."""
    if type(market_date) is not date:
        raise ObservationError("market date is invalid")
    tickers, required = _common.strategy_scope(
        ObservationError, strategy_id, _SPEC.invalid_scope_error
    )
    rows = []
    for ticker in tickers:
        rows.extend(
            con.execute(
                "SELECT ticker, date, open, high, low, close, volume, source, fetched_at "
                "FROM prices WHERE ticker = ? AND date <= ? "
                "ORDER BY date DESC LIMIT ?",
                [ticker, market_date, required],
            ).fetchall()
        )
    captured_at = observed_at or datetime.now(timezone.utc)
    init_schema(con)
    with engine_db.transaction(con):
        result = _common.capture_rows(
            _SPEC, con, rows, observed_at=captured_at, include_skipped=True
        )
    return {
        "schema_version": OBSERVATION_SCHEMA_VERSION,
        "strategy_id": strategy_id,
        "market_date": market_date.isoformat(),
        "required_tickers": tickers,
        "required_rows_per_ticker": required,
        "observed_at": _timestamp(captured_at),
        **result,
    }


def observation_for_price_row(
    con: duckdb.DuckDBPyConnection, row: tuple
) -> dict | None:
    """Return and verify the immutable observation matching one current row."""
    return _common.observation_for_row(_SPEC, con, row)


def status(con: duckdb.DuckDBPyConnection) -> dict:
    """Return bounded revision-ledger coverage without exposing full price rows."""
    return _common.ledger_status(
        _SPEC,
        con,
        first_date_key="first_market_date",
        last_date_key="last_market_date",
    )


def _warn_skipped(result: dict) -> None:
    skipped = result.get("skipped_inconsistent") or []
    if skipped:
        sample = ", ".join(f"{item['ticker']}/{item['market_date']}" for item in skipped[:5])
        print(
            f"[agent-price-observations] warning skipped_provisional_bars={len(skipped)} "
            f"sample={sample}",
            file=sys.stderr,
        )


def main(argv: list[str] | None = None) -> int:
    return _common.run_cli(
        __doc__,
        error_type=ObservationError,
        capture_fn=capture_strategy_scope,
        status_fn=status,
        argv=argv,
        post_print=_warn_skipped,
    )


if __name__ == "__main__":
    raise SystemExit(main())
