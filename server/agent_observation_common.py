"""Shared normalized append-only observation helpers for agent data ledgers."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import duckdb

from engine.lib import db as engine_db
from engine.lib.provenance import canonical_sha256
from engine.lib.settings import DEFAULT_DB
from sim.strategies.configs import config_by_id

SOURCE_NAME = "yfinance"
OBSERVATION_SCHEMA_VERSION = 1
CLASSIFICATIONS = frozenset(
    {"baseline_snapshot", "unchanged_observation", "value_revision"}
)


@dataclass(frozen=True)
class NormalizedLedgerSpec:
    table: str
    error_type: type[ValueError]
    source_adapter: str
    source_adapter_version: str
    key_columns: tuple[str, ...]
    value_columns: tuple[str, ...]
    date_column: str
    duplicate_error: str
    backward_error: str
    invalid_identity_error: str
    invalid_ledger_error: str
    invalid_classification_error: str
    invalid_scope_error: str
    normalizer: Callable[..., tuple[dict, dict, datetime]]
    identity_key_fields: Callable[[tuple], dict]
    row_key: Callable[[tuple], tuple]
    skip_handler: Callable[[tuple, Exception], dict | None] | None = None


def utc_datetime(error_type: type[ValueError], value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise error_type(f"{field} must be a datetime")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def iso_timestamp(error_type: type[ValueError], value: datetime) -> str:
    return utc_datetime(error_type, value, "timestamp").isoformat().replace("+00:00", "Z")


def library_version(package: str = "yfinance") -> str:
    try:
        return version(package)
    except PackageNotFoundError:
        return "unknown"


def next_id(con: duckdb.DuckDBPyConnection, table: str) -> int:
    return int(con.execute(f"SELECT COALESCE(MAX(id), 0) + 1 FROM {table}").fetchone()[0])


def strategy_scope(
    error_type: type[ValueError], strategy_id: str, invalid_msg: str
) -> tuple[list[str], int]:
    try:
        config = config_by_id(strategy_id)
    except KeyError as exc:
        raise error_type("strategy is unavailable") from exc
    params = config.get("params")
    if not isinstance(params, dict):
        raise error_type("strategy parameters are invalid")
    tickers = set()
    for field in ("assets", "sectors"):
        values = params.get(field, [])
        if isinstance(values, list):
            tickers.update(value for value in values if isinstance(value, str))
    for field in ("cash_proxy", "ticker"):
        value = params.get(field)
        if isinstance(value, str):
            tickers.add(value)
    raw_lookbacks = params.get("lookbacks")
    if raw_lookbacks is None:
        raw_lookbacks = [params.get("lookback")]
    lookbacks = [
        value for value in raw_lookbacks
        if isinstance(value, int) and not isinstance(value, bool)
    ]
    if not tickers or not lookbacks or len(lookbacks) != len(raw_lookbacks):
        raise error_type(invalid_msg)
    return sorted(tickers), max(lookbacks) + 1


def capture_rows(
    spec: NormalizedLedgerSpec,
    con: duckdb.DuckDBPyConnection,
    rows: list[tuple],
    *,
    observed_at: datetime,
    include_skipped: bool = False,
) -> dict:
    """Append changed normalized observations. The caller owns the transaction."""
    observed_at = utc_datetime(spec.error_type, observed_at, "observation time")
    lib_ver = library_version()
    prepared = []
    seen = set()
    skipped = []
    for row in rows:
        try:
            normalized, value_record, source_fetched_at = spec.normalizer(
                row, observed_at=observed_at
            )
        except Exception as exc:
            if spec.skip_handler is not None:
                skip_item = spec.skip_handler(row, exc)
                if skip_item is not None:
                    skipped.append(skip_item)
                    continue
            raise
        key = spec.row_key(row)
        if key in seen:
            raise spec.error_type(spec.duplicate_error)
        seen.add(key)
        prepared.append((row, normalized, value_record, source_fetched_at))

    inserted = baseline = unchanged = revisions = 0
    nid = next_id(con, spec.table)
    key_where = " AND ".join(f"{col} = ?" for col in spec.key_columns)
    n_key = len(spec.key_columns)
    n_val = len(spec.value_columns)
    insert_cols = (
        "id", "schema_version", *spec.key_columns, *spec.value_columns,
        "source", "source_fetched_at", "observed_at",
        "source_adapter", "source_adapter_version", "source_library_version",
        "normalized_sha256", "value_sha256", "observation_sequence",
        "value_revision", "classification", "previous_observation_sha256",
        "observation_sha256",
    )
    placeholders = ", ".join("?" for _ in insert_cols)
    for row, normalized, value_record, source_fetched_at in prepared:
        key_vals = list(row[:n_key])
        latest = con.execute(
            "SELECT source_fetched_at, normalized_sha256, value_sha256, "
            "observation_sequence, value_revision, observation_sha256 "
            f"FROM {spec.table} WHERE {key_where} "
            "ORDER BY observation_sequence DESC LIMIT 1",
            key_vals,
        ).fetchone()
        normalized_sha256 = canonical_sha256(normalized)
        value_sha256 = canonical_sha256(value_record)
        if (
            latest is not None
            and utc_datetime(spec.error_type, latest[0], "stored source fetched_at")
            == source_fetched_at
            and latest[1] == normalized_sha256
            and latest[2] == value_sha256
        ):
            continue
        if latest is None:
            sequence, revision = 1, 1
            classification, previous = "baseline_snapshot", None
            baseline += 1
        else:
            if source_fetched_at < utc_datetime(
                spec.error_type, latest[0], "stored source fetched_at"
            ):
                raise spec.error_type(spec.backward_error)
            sequence = int(latest[3]) + 1
            previous = latest[5]
            if value_sha256 == latest[2]:
                revision = int(latest[4])
                classification = "unchanged_observation"
                unchanged += 1
            else:
                revision = int(latest[4]) + 1
                classification = "value_revision"
                revisions += 1
        identity = {
            "schema_version": OBSERVATION_SCHEMA_VERSION,
            **spec.identity_key_fields(row),
            "normalized_sha256": normalized_sha256,
            "value_sha256": value_sha256,
            "source_fetched_at": iso_timestamp(spec.error_type, source_fetched_at),
            "observed_at": iso_timestamp(spec.error_type, observed_at),
            "source_adapter": spec.source_adapter,
            "source_adapter_version": spec.source_adapter_version,
            "source_library_version": lib_ver,
            "observation_sequence": sequence,
            "value_revision": revision,
            "classification": classification,
            "previous_observation_sha256": previous,
        }
        observation_sha256 = canonical_sha256(identity)
        con.execute(
            f"INSERT INTO {spec.table} ({', '.join(insert_cols)}) VALUES ({placeholders})",
            [
                nid,
                OBSERVATION_SCHEMA_VERSION,
                *row[: n_key + n_val],
                row[n_key + n_val],
                source_fetched_at.replace(tzinfo=None),
                observed_at.replace(tzinfo=None),
                spec.source_adapter,
                spec.source_adapter_version,
                lib_ver,
                normalized_sha256,
                value_sha256,
                sequence,
                revision,
                classification,
                previous,
                observation_sha256,
            ],
        )
        nid += 1
        inserted += 1
    out = {
        "selected_rows": len(rows),
        "inserted_observations": inserted,
        "baseline_snapshots": baseline,
        "unchanged_observations": unchanged,
        "value_revisions": revisions,
    }
    if include_skipped:
        out["skipped_inconsistent"] = skipped
    return out


def observation_for_row(
    spec: NormalizedLedgerSpec, con: duckdb.DuckDBPyConnection, row: tuple
) -> dict | None:
    """Return and verify the latest immutable observation matching one cache row."""
    exists = con.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name = ?",
        [spec.table],
    ).fetchone()
    if exists is None:
        return None
    data_cols = (*spec.key_columns, *spec.value_columns, "source", "source_fetched_at")
    where = " AND ".join(f"{col} = ?" for col in data_cols)
    match = con.execute(
        "SELECT schema_version, observed_at, source_adapter, "
        "source_adapter_version, source_library_version, normalized_sha256, "
        "value_sha256, observation_sequence, value_revision, classification, "
        "previous_observation_sha256, observation_sha256 "
        f"FROM {spec.table} WHERE {where} "
        "ORDER BY observation_sequence DESC LIMIT 1",
        list(row),
    ).fetchone()
    if match is None:
        return None
    observed_at = utc_datetime(spec.error_type, match[1], "stored observation time")
    normalized, value_record, source_fetched_at = spec.normalizer(
        row, observed_at=observed_at
    )
    identity = {
        "schema_version": match[0],
        **spec.identity_key_fields(row),
        "normalized_sha256": match[5],
        "value_sha256": match[6],
        "source_fetched_at": iso_timestamp(spec.error_type, source_fetched_at),
        "observed_at": iso_timestamp(spec.error_type, observed_at),
        "source_adapter": match[2],
        "source_adapter_version": match[3],
        "source_library_version": match[4],
        "observation_sequence": match[7],
        "value_revision": match[8],
        "classification": match[9],
        "previous_observation_sha256": match[10],
    }
    if (
        match[0] != OBSERVATION_SCHEMA_VERSION
        or match[2] != spec.source_adapter
        or match[3] != spec.source_adapter_version
        or match[9] not in CLASSIFICATIONS
        or canonical_sha256(normalized) != match[5]
        or canonical_sha256(value_record) != match[6]
        or canonical_sha256(identity) != match[11]
    ):
        raise spec.error_type(spec.invalid_identity_error)
    return {
        **identity,
        "source_library_version": match[4],
        "observation_sha256": match[11],
        "normalized": normalized,
    }


def verify_ledger(spec: NormalizedLedgerSpec, con: duckdb.DuckDBPyConnection) -> None:
    data_cols = (*spec.key_columns, *spec.value_columns, "source", "source_fetched_at")
    n_data = len(data_cols)
    select_cols = (
        *data_cols,
        "observed_at",
        "source_adapter",
        "source_adapter_version",
        "source_library_version",
        "normalized_sha256",
        "value_sha256",
        "observation_sequence",
        "value_revision",
        "classification",
        "previous_observation_sha256",
        "observation_sha256",
        "schema_version",
    )
    order_cols = ", ".join((*spec.key_columns, "observation_sequence"))
    rows = con.execute(
        f"SELECT {', '.join(select_cols)} FROM {spec.table} ORDER BY {order_cols}"
    ).fetchall()
    previous_by_key: dict[tuple, tuple[int, int, str, str]] = {}
    for row in rows:
        data_slice = row[:n_data]
        (
            observed_raw,
            adapter,
            adapter_ver,
            lib_ver,
            norm_sha,
            val_sha,
            seq,
            rev,
            cls,
            prev_sha,
            obs_sha,
            schema_ver,
        ) = row[n_data:]
        observed_at = utc_datetime(spec.error_type, observed_raw, "stored observation time")
        normalized, value_record, source_fetched_at = spec.normalizer(
            data_slice, observed_at=observed_at
        )
        key = spec.row_key(data_slice)
        previous = previous_by_key.get(key)
        expected_sequence = 1 if previous is None else previous[0] + 1
        expected_previous = None if previous is None else previous[3]
        if previous is None:
            expected_revision = 1
            expected_classification = "baseline_snapshot"
        elif val_sha == previous[2]:
            expected_revision = previous[1]
            expected_classification = "unchanged_observation"
        else:
            expected_revision = previous[1] + 1
            expected_classification = "value_revision"
        identity = {
            "schema_version": OBSERVATION_SCHEMA_VERSION,
            **spec.identity_key_fields(data_slice),
            "normalized_sha256": norm_sha,
            "value_sha256": val_sha,
            "source_fetched_at": iso_timestamp(spec.error_type, source_fetched_at),
            "observed_at": iso_timestamp(spec.error_type, observed_at),
            "source_adapter": adapter,
            "source_adapter_version": adapter_ver,
            "source_library_version": lib_ver,
            "observation_sequence": seq,
            "value_revision": rev,
            "classification": cls,
            "previous_observation_sha256": prev_sha,
        }
        if (
            schema_ver != OBSERVATION_SCHEMA_VERSION
            or adapter != spec.source_adapter
            or adapter_ver != spec.source_adapter_version
            or seq != expected_sequence
            or rev != expected_revision
            or cls != expected_classification
            or prev_sha != expected_previous
            or canonical_sha256(normalized) != norm_sha
            or canonical_sha256(value_record) != val_sha
            or canonical_sha256(identity) != obs_sha
        ):
            raise spec.error_type(spec.invalid_ledger_error)
        previous_by_key[key] = (seq, rev, val_sha, obs_sha)


def ledger_status(
    spec: NormalizedLedgerSpec,
    con: duckdb.DuckDBPyConnection,
    *,
    first_date_key: str,
    last_date_key: str,
    extra_empty: dict | None = None,
    extra_populated: Callable[[duckdb.DuckDBPyConnection], dict] | None = None,
) -> dict:
    exists = con.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name = ?",
        [spec.table],
    ).fetchone()
    empty = {
        "schema_version": 1,
        "status": "not_initialized",
        "observation_count": 0,
        "ticker_count": 0,
        first_date_key: None,
        last_date_key: None,
        "first_observed_at": None,
        "last_observed_at": None,
        **(extra_empty or {}),
        "classification_counts": {name: 0 for name in sorted(CLASSIFICATIONS)},
        "raw_retained": False,
        "point_in_time_scope": "normalized_observations_after_capture_only",
        "execution_authority": "none",
    }
    if exists is None:
        return empty
    verify_ledger(spec, con)
    row = con.execute(
        f"SELECT COUNT(*), COUNT(DISTINCT ticker), MIN({spec.date_column}), "
        f"MAX({spec.date_column}), MIN(observed_at), MAX(observed_at) "
        f"FROM {spec.table}"
    ).fetchone()
    classifications = {name: 0 for name in sorted(CLASSIFICATIONS)}
    for classification, count in con.execute(
        f"SELECT classification, COUNT(*) FROM {spec.table} GROUP BY classification"
    ).fetchall():
        if classification not in CLASSIFICATIONS:
            raise spec.error_type(spec.invalid_classification_error)
        classifications[classification] = int(count)
    extras = extra_populated(con) if extra_populated is not None else {}
    return {
        **empty,
        "status": "capturing" if row[0] else "initialized_empty",
        "observation_count": int(row[0]),
        "ticker_count": int(row[1]),
        first_date_key: None if row[2] is None else row[2].isoformat(),
        last_date_key: None if row[3] is None else row[3].isoformat(),
        "first_observed_at": None if row[4] is None else iso_timestamp(spec.error_type, row[4]),
        "last_observed_at": None if row[5] is None else iso_timestamp(spec.error_type, row[5]),
        **extras,
        "classification_counts": classifications,
    }


def run_cli(
    description: str | None,
    *,
    error_type: type[ValueError],
    capture_fn: Callable[[duckdb.DuckDBPyConnection, str, date], dict],
    status_fn: Callable[[duckdb.DuckDBPyConnection], dict],
    argv: list[str] | None = None,
    post_print: Callable[[dict], None] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("command", choices=("capture", "status"))
    parser.add_argument("--strategy", default="dual_momentum")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args(argv)
    con = engine_db.connect(args.db, read_only=args.command == "status")
    try:
        if args.command == "capture":
            market_date = engine_db.latest_operational_market_date(con)
            if market_date is None:
                raise error_type("no breadth-qualified market date")
            result = capture_fn(con, args.strategy, market_date)
        else:
            result = status_fn(con)
    finally:
        con.close()
    print(json.dumps(result, sort_keys=True))
    if post_print is not None:
        post_print(result)
    return 0
