#!/usr/bin/env python3
"""Publish an immutable, consistent read-only copy of the engine database."""
from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from datetime import time as clock_time
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb

from engine.lib import db as engine_db
from engine.lib import resources, store_limits
from engine.lib.settings import DEFAULT_DB, DUCKDB_STORAGE_VERSION, REPO_ROOT
from engine.lib.snapshots import (
    COLD_APPEND_FRONTIERS,
    COLD_TABLE_LAYOUTS,
    KEEP_PREVIOUS_SNAPSHOTS,
    LATEST_NAME,
    SNAPSHOT_PATTERN,
    GenerationError,
    pin_latest_generation,
    query_fingerprint,
    retention_plan,
    snapshot_directory,
    source_storage_identity,
    table_logical_sha256,
    verified_snapshot_file,
)
from tools import backup_database

COLD_TABLES = COLD_TABLE_LAYOUTS
_PUBLICATION_LOCK_HELD: ContextVar[bool] = ContextVar(
    "generation_publication_lock_held", default=False,
)
_LOG = logging.getLogger(__name__)


# Every DuckDB connection publication opens is capped and spills to the snapshot directory;
# DuckDB's default (80% of host memory) let the first 12 GB generation reach 24 GB RSS.
PUBLISH_MEMORY_LIMIT = "4GB"
CAPTURE_LOCK_WAIT_S = 30.0
# Bulk inserts must spill inside the same allowance; parallel ordered inserts pin buffers.
PUBLISH_THREADS = 1
SPILL_DIRECTORY = ".spill"
# Publication cadence. The nightly, P15 scoring and P15 pre-open publish themselves.
# Publish-on-change runs
# on the :12/:42 timer but publishes only on weekdays during US market hours (New York
# 09:30-16:00) and only while the newest generation (from any publisher) is at least this
# old: once every three hours on the half-hour timer. Weekends carry only job publications.
PUBLISH_ON_CHANGE_MIN_INTERVAL = timedelta(minutes=175)
PUBLISH_ON_CHANGE_FAILURE_BACKOFF = timedelta(hours=1)
PUBLISH_ON_CHANGE_ATTEMPT_FILE = ".publish-on-change-attempt.json"
MARKET_HOURS_ET = (clock_time(9, 30), clock_time(16, 0))
_NEW_YORK = ZoneInfo("America/New_York")
# Each generation's per-table storage signatures, beside the generations (retention only
# touches generation files), so publish-on-change can tell which tables changed since.
STORAGE_SIGNATURES_FILE = "storage-signatures.json"
_STAGED_LATEST = f".{LATEST_NAME}.tmp"
# Tables no code the API imports names: a change confined to them is not worth a copy.
# Every other table, including any added later, counts as read by the board or evidence.
UNREAD_TABLES = frozenset({"main.pit_import_batches", "main.pit_import_rows"})


def _bounded(connection: duckdb.DuckDBPyConnection, directory: Path):
    connection.execute(f"SET memory_limit='{PUBLISH_MEMORY_LIMIT}'")
    connection.execute(f"SET threads={PUBLISH_THREADS}")
    connection.execute("SET preserve_insertion_order=false")
    connection.execute(
        f"SET temp_directory={backup_database._sql_string(str(directory / SPILL_DIRECTORY))}"
    )
    return connection


def _bounded_readonly(
    connection: duckdb.DuckDBPyConnection,
    directory: Path,
    *,
    threads: int | None = None,
    memory_limit: str | None = None,
):
    """Higher-throughput bounded settings for read-only verification/hashing/export."""
    resolved_threads = threads if threads is not None else min(8, os.cpu_count() or 2)
    resolved_mem = memory_limit if memory_limit is not None else PUBLISH_MEMORY_LIMIT
    connection.execute(f"SET memory_limit='{resolved_mem}'")
    connection.execute(f"SET threads={max(1, int(resolved_threads))}")
    connection.execute("SET preserve_insertion_order=false")
    connection.execute(
        f"SET temp_directory={backup_database._sql_string(str(directory / SPILL_DIRECTORY))}"
    )
    return connection


class SnapshotError(RuntimeError):
    """The snapshot could not be published without disturbing the prior one."""


class PublicationBusy(SnapshotError):
    """A publish-on-change run found a publication or producer already running."""


# A blocking wait outlasts one publish-on-change run (its unit stops it after 45 minutes)
# and then fails instead of holding the nightly forever.
PUBLICATION_WAIT_SECONDS = 50 * 60
PUBLICATION_POLL_SECONDS = 1.0


def _unlock_inherited(descriptor: int) -> None:
    """Release a caller-owned flock; a descriptor that is already closed holds no lock."""
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    except OSError as exc:
        if exc.errno != errno.EBADF:
            raise


@contextmanager
def _publication_window(directory: Path, *, blocking: bool = True,
                        wait_seconds: float | None = None):
    """Serialize install, pointer publication, verification, and garbage collection.

    A blocking caller waits at most ``wait_seconds`` (default ``PUBLICATION_WAIT_SECONDS``)
    and then raises ``PublicationBusy``; a non-blocking caller fails at once.
    """
    lock_path = directory / ".generation-publish.lock"
    created = not lock_path.exists()
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(lock_path, flags, 0o600)
    try:
        if created:
            _sync_directory(directory)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise SnapshotError("generation publication lock is not a regular file")
        limit = PUBLICATION_WAIT_SECONDS if wait_seconds is None else wait_seconds
        deadline = time.monotonic() + (limit if blocking else 0.0)
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    detail = "" if not blocking else f" after waiting {limit:.0f}s"
                    raise PublicationBusy(f"another publication is running{detail}") from exc
                time.sleep(min(PUBLICATION_POLL_SECONDS, max(deadline - time.monotonic(), 0.0)))
        token = _PUBLICATION_LOCK_HELD.set(True)
        try:
            yield
        finally:
            _PUBLICATION_LOCK_HELD.reset(token)
    finally:
        os.close(descriptor)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sync_file(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _mkdir_durable(root: Path, directory: Path) -> None:
    """Create and fsync every directory entry from root through directory."""
    relative = directory.relative_to(root)
    current = root
    for part in relative.parts:
        child = current / part
        created = not child.exists()
        child.mkdir(mode=0o700, exist_ok=True)
        if created:
            _sync_directory(child)
            _sync_directory(current)
        current = child


def _identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _qualified(schema: str, table: str, *, database: str | None = None) -> str:
    names = (schema, table) if database is None else (database, schema, table)
    return ".".join(_identifier(name) for name in names)


def _capture_cohort(repo_root: Path, snapshot: dict) -> dict[str, dict[str, bytes]]:
    sections: dict[str, dict[str, bytes]] = {
        "prospective_evidence": {},
        "operational_artifacts": {},
        "operational_controls": {},
    }
    for relative in backup_database.EVIDENCE_FILES:
        sections["prospective_evidence"][relative] = backup_database._read_source_file(
            repo_root, relative, "prospective evidence", data_dir=repo_root / "data",
        )
    for relative in backup_database._operational_files(snapshot["latest_price_date"]):
        sections["operational_artifacts"][relative] = backup_database._read_source_file(
            repo_root, relative, "operational artifact", data_dir=repo_root / "data",
        )
    for relative in backup_database.OPTIONAL_OPERATIONAL_CONTROL_FILES:
        try:
            content = backup_database._read_source_file(
                repo_root, relative, "operational control", data_dir=repo_root / "data",
            )
        except backup_database.SourceFileMissing:
            continue
        sections["operational_controls"][relative] = content
    return sections


def _install_bytes(directory: Path, content: bytes) -> dict:
    digest = hashlib.sha256(content).hexdigest()
    relative = Path("blobs") / digest[:2] / digest
    destination = directory / relative
    _mkdir_durable(directory, destination.parent)
    valid = (
        destination.exists()
        and not destination.is_symlink()
        and destination.stat().st_size == len(content)
        and _sha256(destination) == digest
    )
    if not valid:
        descriptor, temporary_name = tempfile.mkstemp(
            dir=destination.parent, prefix=f".{destination.name}.", suffix=".tmp",
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                os.fchmod(handle.fileno(), 0o400)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
            _sync_directory(destination.parent)
        finally:
            temporary.unlink(missing_ok=True)
    return {"path": relative.as_posix(), "size_bytes": len(content), "sha256": digest}


def _install_cohort(directory: Path, captured: dict[str, dict[str, bytes]]) -> dict:
    return {
        section: {
            relative: _install_bytes(directory, content)
            for relative, content in sorted(records.items())
        }
        for section, records in captured.items()
    }


def _cold_specs(connection: duckdb.DuckDBPyConnection) -> dict[str, dict]:
    database = connection.execute("SELECT current_database()").fetchone()[0]
    available = {
        f"{schema}.{table}": sql
        for schema, table, sql in connection.execute(
            "SELECT schema_name, table_name, sql FROM duckdb_tables() "
            "WHERE database_name=? AND NOT internal AND NOT temporary",
            [database],
        ).fetchall()
    }
    specs = {}
    for qualified_name, (availability, keys) in COLD_TABLES.items():
        if qualified_name not in available:
            continue
        schema, table = qualified_name.split(".", 1)
        columns = [
            {"name": name, "type": data_type}
            for name, data_type in connection.execute(
                "SELECT column_name, data_type FROM duckdb_columns() "
                "WHERE database_name=? AND schema_name=? AND table_name=? "
                "ORDER BY column_index",
                [database, schema, table],
            ).fetchall()
        ]
        if availability not in {column["name"] for column in columns}:
            raise SnapshotError(f"cold table lacks availability column: {qualified_name}")
        append_key = COLD_APPEND_FRONTIERS.get(qualified_name)
        append_frontier = None
        if append_key is not None:
            append_frontier = connection.execute(
                f"SELECT MAX({_identifier(append_key)}) FROM "
                f"{_qualified(schema, table)}"
            ).fetchone()[0]
        specs[qualified_name] = {
            "schema": schema,
            "table": table,
            "availability_column": availability,
            "key_columns": list(keys),
            "create_sql": available[qualified_name],
            "columns": columns,
            "indexes": [
                sql
                for (sql,) in connection.execute(
                    "SELECT sql FROM duckdb_indexes() WHERE database_name=? "
                    "AND schema_name=? AND table_name=? ORDER BY index_name",
                    [database, schema, table],
                ).fetchall()
            ],
            "append_key": append_key,
            "append_frontier": append_frontier,
        }
    return specs


def _partition_where(spec: dict, partition: str) -> str:
    column = _identifier(spec["availability_column"])
    if partition == "__null__":
        return f"{column} IS NULL"
    return f"CAST({column} AS DATE) = DATE {backup_database._sql_string(partition)}"


def _partition_fingerprint(
    connection: duckdb.DuckDBPyConnection, spec: dict, where: str,
) -> tuple[str, int, int, list | None, list | None]:
    table = _qualified(spec["schema"], spec["table"])
    return query_fingerprint(
        connection, f"SELECT * FROM {table} WHERE {where}",
        order_by=tuple(spec["key_columns"]),
        key_columns=tuple(spec["key_columns"]),
    )


def _partition_rows(
    connection: duckdb.DuckDBPyConnection, spec: dict, relation: str,
) -> dict[str, int]:
    """Rows per availability partition of ``relation``, a copy of ``spec``'s table."""
    column = _identifier(spec["availability_column"])
    return {
        str(partition): int(rows) for partition, rows in connection.execute(
            f"SELECT COALESCE(CAST(CAST({column} AS DATE) AS VARCHAR), '__null__'), COUNT(*) "
            f"FROM {relation} GROUP BY 1 ORDER BY 1"
        ).fetchall()
    }


def _view_part_paths(
    connection: duckdb.DuckDBPyConnection, spec: dict, database: str,
) -> list[str]:
    """The Parquet files an attached generation's cold view reads, in its own order."""
    row = connection.execute(
        "SELECT sql FROM duckdb_views() WHERE database_name=? AND schema_name=? AND view_name=?",
        [database, spec["schema"], spec["table"]],
    ).fetchone()
    literals = re.findall(r"'((?:[^']|'')*)'", "" if row is None else row[0])
    return [text.replace("''", "'") for text in literals if text.endswith(".parquet")]


_APPEND_VERIFY_SLICE_THRESHOLD = 50_000
_APPEND_VERIFY_BLOB_SLICE_THRESHOLD = 2_000
_APPEND_VERIFY_MAX_WORKERS = 8
_APPEND_VERIFY_BLOB_MAX_WORKERS = 2


def _has_blob_column(spec: dict) -> bool:
    return any(str(c.get("type", "")).upper() == "BLOB" for c in spec["columns"])


def _verify_unkeyed_cold_sliced(
    connection: duckdb.DuckDBPyConnection,
    previous_path: Path,
    capture_path: Path | None,
    schema: str,
    table: str,
    spec: dict,
    previous_alias: str,
) -> int:
    """Partitioned exact multiset check (previous EXCEPT ALL current) for large unkeyed cold tables."""
    previous = _qualified(schema, table, database=previous_alias)
    current = _qualified(schema, table)
    avail_col = spec.get("availability_column")
    has_blob = _has_blob_column(spec)
    part_split_threshold = 10_000 if has_blob else 1_500_000
    part_target_rows = 2_000 if has_blob else 1_000_000
    hash_expr = "hash(" + ", ".join(_identifier(c["name"]) for c in spec["columns"]) + ")"
    slices: list[tuple[str | None, int, int]] = []
    if avail_col:
        avail_id = _identifier(avail_col)
        parts = connection.execute(
            f"SELECT COALESCE(CAST(CAST({avail_id} AS DATE) AS VARCHAR), '__null__'), COUNT(*) "
            f"FROM {previous} GROUP BY 1 ORDER BY 2 DESC"
        ).fetchall()
        for pval, cnt in parts:
            if int(cnt) > part_split_threshold:
                nb = max(2, math.ceil(int(cnt) / part_target_rows))
                for b in range(nb):
                    slices.append((str(pval), nb, b))
            else:
                slices.append((str(pval), 1, 0))
    else:
        for b in range(32):
            slices.append((None, 32, b))
    if not slices:
        return 0

    def _run_batch(
        batch: list[tuple[str | None, int, int]],
        con: duckdb.DuckDBPyConnection,
        prev_ref: str,
        curr_ref: str,
        stop_event: threading.Event,
    ) -> int:
        avail_id = _identifier(avail_col) if avail_col else ""
        for pval, nb, b in batch:
            if stop_event.is_set():
                return 0
            if pval is None:
                where = f"{hash_expr} % {nb} = {b}"
                params: list = []
            elif pval == "__null__":
                where = f"CAST({avail_id} AS DATE) IS NULL"
                params = []
                if nb > 1:
                    where = f"({where}) AND ({hash_expr} % {nb} = {b})"
            else:
                where = f"CAST({avail_id} AS DATE) = CAST(? AS DATE)"
                params = [pval]
                if nb > 1:
                    where = f"({where}) AND ({hash_expr} % {nb} = {b})"
            miss = con.execute(
                f"SELECT COUNT(*) FROM ((SELECT * FROM {prev_ref} WHERE {where}) "
                f"EXCEPT ALL (SELECT * FROM {curr_ref} WHERE {where}))",
                params + params,
            ).fetchone()[0]
            if miss:
                stop_event.set()
                return int(miss)
        return 0

    stop_event = threading.Event()
    if capture_path is None or len(slices) <= 1:
        return _run_batch(slices, connection, previous, current, stop_event)

    spill_dir = previous_path.parent
    max_workers = _APPEND_VERIFY_BLOB_MAX_WORKERS if has_blob else _APPEND_VERIFY_MAX_WORKERS
    workers = min(max_workers, len(slices), max(1, os.cpu_count() or 1))
    batches = [slices[i::workers] for i in range(workers)]
    prev_sql = backup_database._sql_string(str(previous_path))
    curr_sql = backup_database._sql_string(str(capture_path))

    def _worker(batch: list[tuple[str | None, int, int]]) -> int:
        worker_con = _bounded_readonly(
            duckdb.connect(), spill_dir, threads=1, memory_limit="2GB",
        )
        try:
            worker_con.execute(f"ATTACH {prev_sql} AS prev_gen (READ_ONLY)")
            worker_con.execute(f"ATTACH {curr_sql} AS curr_gen (READ_ONLY)")
            return _run_batch(
                batch,
                worker_con,
                _qualified(schema, table, database="prev_gen"),
                _qualified(schema, table, database="curr_gen"),
                stop_event,
            )
        finally:
            worker_con.close()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_worker, [b for b in batches if b]))
    return sum(results)


def _verify_keyed_cold_sliced(
    connection: duckdb.DuckDBPyConnection,
    previous_path: Path,
    capture_path: Path | None,
    schema: str,
    table: str,
    spec: dict,
    previous_alias: str,
    append_key: str,
    frontier: int,
    previous_count: int,
) -> int:
    """Range-sliced exact multiset check for large append-keyed cold tables (<= frontier)."""
    previous = _qualified(schema, table, database=previous_alias)
    current = _qualified(schema, table)
    key = _identifier(append_key)
    min_prev = connection.execute(
        f"SELECT MIN({key}) FROM {previous} WHERE {key}<=?", [frontier],
    ).fetchone()[0]
    min_curr = connection.execute(
        f"SELECT MIN({key}) FROM {current} WHERE {key}<=?", [frontier],
    ).fetchone()[0]
    if min_prev is None and min_curr is None:
        return 0
    lo_all = min(x for x in (min_prev, min_curr) if x is not None)
    has_blob = _has_blob_column(spec)
    target_rows = 2_000 if has_blob else 250_000
    max_slices = 512 if has_blob else 128
    num_slices = max(8, min(max_slices, math.ceil(max(1, previous_count) / target_rows)))
    step = max(1, (frontier - lo_all + num_slices) // num_slices)
    slices: list[tuple[int, int]] = []
    cur = lo_all
    while cur <= frontier:
        hi = min(frontier, cur + step - 1)
        slices.append((cur, hi))
        cur = hi + 1

    def _run_batch(
        batch: list[tuple[int, int]],
        con: duckdb.DuckDBPyConnection,
        prev_ref: str,
        curr_ref: str,
        stop_event: threading.Event,
    ) -> int:
        for lo, hi in batch:
            if stop_event.is_set():
                return 0
            cp = con.execute(
                f"SELECT COUNT(*) FROM {prev_ref} WHERE {key} BETWEEN ? AND ?", [lo, hi],
            ).fetchone()[0]
            cc = con.execute(
                f"SELECT COUNT(*) FROM {curr_ref} WHERE {key} BETWEEN ? AND ?", [lo, hi],
            ).fetchone()[0]
            if cp != cc:
                stop_event.set()
                return 1
            if cp == 0:
                continue
            miss = con.execute(
                f"SELECT COUNT(*) FROM ((SELECT * FROM {prev_ref} WHERE {key} BETWEEN ? AND ?) "
                f"EXCEPT ALL (SELECT * FROM {curr_ref} WHERE {key} BETWEEN ? AND ?))",
                [lo, hi, lo, hi],
            ).fetchone()[0]
            if miss:
                stop_event.set()
                return int(miss)
        return 0

    stop_event = threading.Event()
    if capture_path is None or len(slices) <= 1:
        return _run_batch(slices, connection, previous, current, stop_event)

    spill_dir = previous_path.parent
    max_workers = _APPEND_VERIFY_BLOB_MAX_WORKERS if has_blob else _APPEND_VERIFY_MAX_WORKERS
    workers = min(max_workers, len(slices), max(1, os.cpu_count() or 1))
    batches = [slices[i::workers] for i in range(workers)]
    prev_sql = backup_database._sql_string(str(previous_path))
    curr_sql = backup_database._sql_string(str(capture_path))

    def _worker(batch: list[tuple[int, int]]) -> int:
        worker_con = _bounded_readonly(
            duckdb.connect(), spill_dir, threads=1, memory_limit="2GB",
        )
        try:
            worker_con.execute(f"ATTACH {prev_sql} AS prev_gen (READ_ONLY)")
            worker_con.execute(f"ATTACH {curr_sql} AS curr_gen (READ_ONLY)")
            return _run_batch(
                batch,
                worker_con,
                _qualified(schema, table, database="prev_gen"),
                _qualified(schema, table, database="curr_gen"),
                stop_event,
            )
        finally:
            worker_con.close()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_worker, [b for b in batches if b]))
    return sum(results)


def _verify_append_only_prefix(
    connection: duckdb.DuckDBPyConnection,
    previous_info,
    row_counts: dict[str, int],
    cold_specs: dict[str, dict],
) -> dict[str, set[str]]:
    """Refuse removal, replacement, or insertion behind a published cold frontier.

    Returns each table's unchanged partitions. Every published row was just found in the
    capture, so a partition with its published row count holds exactly its published rows:
    the count is the append frontier, for a table with or without a monotonic key.
    """
    unchanged: dict[str, set[str]] = {}
    if previous_info is None:
        return unchanged
    alias = "previous_generation"
    capture_path = _capture_path_for(connection)
    connection.execute(
        f"ATTACH {backup_database._sql_string(str(previous_info.path))} "
        f"AS {alias} (READ_ONLY)"
    )
    try:
        for qualified_name, spec in sorted(cold_specs.items()):
            previous_count = previous_info.row_counts.get(qualified_name)
            current_count = row_counts.get(qualified_name)
            if (
                type(previous_count) is not int
                or type(current_count) is not int
                or current_count < previous_count
            ):
                raise SnapshotError(
                    f"cold table cardinality regressed below published frontier: {qualified_name}"
                )
            schema, table = qualified_name.split(".", 1)
            previous = _qualified(schema, table, database=alias)
            current = _qualified(schema, table)
            append_key = spec["append_key"]
            slice_threshold = (
                _APPEND_VERIFY_BLOB_SLICE_THRESHOLD
                if _has_blob_column(spec)
                else _APPEND_VERIFY_SLICE_THRESHOLD
            )
            frontier = previous_info.cold_tables.get(qualified_name, {}).get(
                "append_frontier"
            )
            if append_key is None:
                if previous_count > slice_threshold:
                    missing = _verify_unkeyed_cold_sliced(
                        connection, previous_info.path, capture_path,
                        schema, table, spec, alias,
                    )
                else:
                    missing = connection.execute(
                        f"SELECT COUNT(*) FROM ((SELECT * FROM {previous}) EXCEPT ALL "
                        f"(SELECT * FROM {current}))"
                    ).fetchone()[0]
                extra = 0
            elif type(frontier) is int:
                if previous_count > slice_threshold:
                    missing = _verify_keyed_cold_sliced(
                        connection, previous_info.path, capture_path,
                        schema, table, spec, alias, append_key, frontier, previous_count,
                    )
                    extra = 0
                else:
                    key = _identifier(append_key)
                    missing = connection.execute(
                        f"SELECT COUNT(*) FROM ((SELECT * FROM {previous} WHERE {key}<=?) "
                        f"EXCEPT ALL (SELECT * FROM {current} WHERE {key}<=?))",
                        [frontier, frontier],
                    ).fetchone()[0]
                    extra = connection.execute(
                        f"SELECT COUNT(*) FROM ((SELECT * FROM {current} WHERE {key}<=?) "
                        f"EXCEPT ALL (SELECT * FROM {previous} WHERE {key}<=?))",
                        [frontier, frontier],
                    ).fetchone()[0]
            else:
                if previous_count:
                    raise SnapshotError(
                        f"cold table append frontier is unavailable: {qualified_name}"
                    )
                missing = extra = 0
            if missing or extra:
                raise SnapshotError(
                    f"cold table changed at or below published frontier: {qualified_name}"
                )
            recorded = [
                str(previous_info.path.parent / record["path"])
                for record in previous_info.parts if record["table"] == qualified_name
            ]
            if _view_part_paths(connection, spec, alias) == recorded:
                published = _partition_rows(connection, spec, previous)
                unchanged[qualified_name] = {
                    partition for partition, rows in _partition_rows(
                        connection, spec, current,
                    ).items() if published.get(partition) == rows
                }
    except duckdb.Error as exc:
        raise SnapshotError(f"cold append-only verification failed: {exc}") from exc
    finally:
        try:
            connection.execute(f"DETACH {alias}")
        except duckdb.Error:
            pass
    return unchanged


def _capture_path_for(connection: duckdb.DuckDBPyConnection) -> Path | None:
    try:
        row = connection.execute(
            "SELECT path FROM duckdb_databases() WHERE database_name = current_database()"
        ).fetchone()
        if row and row[0] and str(row[0]) != ":memory:" and Path(str(row[0])).is_file():
            return Path(str(row[0]))
    except duckdb.Error:
        pass
    return None


def _parquet_fingerprint(
    connection: duckdb.DuckDBPyConnection,
    spec: dict,
    parquet_path: Path,
    where: str,
) -> tuple[str, int, int, list | None, list | None]:
    """Fingerprint the exported partition Parquet directly when its schema matches the table."""
    rel = f"SELECT * FROM read_parquet({backup_database._sql_string(str(parquet_path))})"
    expected_cols = [(c["name"], c["type"]) for c in spec["columns"]]
    actual_cols = [
        (str(row[0]), str(row[1]))
        for row in connection.execute(f"DESCRIBE {rel}").fetchall()
    ]
    if actual_cols == expected_cols:
        return query_fingerprint(
            connection, rel,
            order_by=tuple(spec["key_columns"]),
            key_columns=tuple(spec["key_columns"]),
        )
    return _partition_fingerprint(connection, spec, where)


def _install_cold_parts(
    connection: duckdb.DuckDBPyConnection,
    directory: Path,
    previous_parts: tuple[dict, ...],
    unchanged: dict[str, set[str]],
    specs: dict[str, dict],
) -> tuple[list[dict], dict[str, set[str]], dict[str, int]]:
    """Reuse the published file of each unchanged partition; export every other partition.

    Returns the parts, the partitions whose published file was reused, and the metrics.
    """
    installed: list[dict] = []
    reused: dict[str, set[str]] = {}
    metrics = {
        "new_bytes": 0, "read_bytes": 0, "serialized_bytes": 0,
        "copy_operations": 0, "frontier_reused_parts": 0,
    }
    previous = {
        (record["table"], record["partition"]): record for record in previous_parts
        if "fingerprint_sha256" in record
    }
    capture_path = _capture_path_for(connection)
    temporary_dir = directory / ".parts"
    _mkdir_durable(directory, temporary_dir)

    for qualified_name, spec in specs.items():
        table = _qualified(spec["schema"], spec["table"])
        order = ", ".join(_identifier(name) for name in spec["key_columns"])
        partitions = list(_partition_rows(connection, spec, table))
        reusable = unchanged.get(qualified_name, set())

        # 1. Verify frontier-reused candidates in parallel (SHA-256 releases GIL).
        def _verify_prior(partition: str, *, _qn=qualified_name, _reusable=reusable) -> tuple[str, dict | None]:
            prior = previous.get((_qn, partition))
            if prior is None or partition not in _reusable:
                return partition, None
            prior_path = directory / prior["path"]
            if (
                prior_path.is_file()
                and not prior_path.is_symlink()
                and prior_path.stat().st_size == prior["size_bytes"]
                and _sha256(prior_path) == prior["sha256"]
            ):
                return partition, dict(prior)
            return partition, None

        reused_map: dict[str, dict] = {}
        to_build: list[str] = []
        if len(partitions) > 2:
            with ThreadPoolExecutor(max_workers=min(8, len(partitions))) as pool:
                for partition, ok_prior in pool.map(_verify_prior, partitions):
                    if ok_prior is not None:
                        reused_map[partition] = ok_prior
                    else:
                        to_build.append(partition)
        else:
            for partition in partitions:
                _, ok_prior = _verify_prior(partition)
                if ok_prior is not None:
                    reused_map[partition] = ok_prior
                else:
                    to_build.append(partition)

        # 2. Export + fingerprint un-reused partitions (in parallel when capture_path exists).
        def _build_one(partition: str, conn: duckdb.DuckDBPyConnection | None, *, _qn=qualified_name, _spec=spec, _table=table, _order=order) -> tuple[dict, dict[str, int]]:
            local_metrics = {"new_bytes": 0, "read_bytes": 0, "serialized_bytes": 0, "copy_operations": 0}
            where = _partition_where(_spec, partition)
            own_conn = conn is None
            active_conn = (
                _bounded_readonly(
                    duckdb.connect(str(capture_path), read_only=True),
                    directory, threads=2,
                )
                if own_conn else conn
            )
            descriptor, temporary_name = tempfile.mkstemp(
                dir=temporary_dir, prefix=f".{_spec['table']}.", suffix=".parquet.tmp",
            )
            os.close(descriptor)
            temporary = Path(temporary_name)
            temporary.unlink()
            try:
                active_conn.execute(
                    f"COPY (SELECT * FROM {_table} WHERE {where} ORDER BY {_order}) "
                    f"TO {backup_database._sql_string(str(temporary))} "
                    "(FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 3)"
                )
                local_metrics["copy_operations"] += 1
                temp_size = temporary.stat().st_size
                local_metrics["serialized_bytes"] += temp_size
                fingerprint, row_count, bytes_read, key_min, key_max = _parquet_fingerprint(
                    active_conn, _spec, temporary, where,
                )
                local_metrics["read_bytes"] += bytes_read
                digest = _sha256(temporary)
                relative = Path("parts") / _spec["table"] / f"{partition}-{digest}.parquet"
                destination = directory / relative
                _mkdir_durable(directory, destination.parent)
                valid = (
                    destination.exists()
                    and not destination.is_symlink()
                    and destination.stat().st_size == temp_size
                    and _sha256(destination) == digest
                )
                if valid:
                    temporary.unlink()
                else:
                    os.chmod(temporary, 0o400)
                    _sync_file(temporary)
                    os.replace(temporary, destination)
                    _sync_directory(destination.parent)
                    local_metrics["new_bytes"] += destination.stat().st_size
                record = {
                    "table": _qn,
                    "partition": partition,
                    "path": relative.as_posix(),
                    "size_bytes": destination.stat().st_size,
                    "sha256": digest,
                    "fingerprint_sha256": fingerprint,
                    "row_count": row_count,
                    "source_bytes": bytes_read,
                    "availability_column": _spec["availability_column"],
                    "availability_min": None if partition == "__null__" else partition,
                    "availability_max": None if partition == "__null__" else partition,
                    "key_min": key_min,
                    "key_max": key_max,
                }
                return record, local_metrics
            finally:
                temporary.unlink(missing_ok=True)
                if own_conn:
                    active_conn.close()

        built_map: dict[str, dict] = {}
        if capture_path is not None and len(to_build) > 2 and capture_path.stat().st_size >= 10_000_000:
            workers = min(6, len(to_build), max(2, (os.cpu_count() or 2) // 2))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for partition, (record, lm) in zip(
                    to_build, pool.map(lambda part: _build_one(part, None), to_build), strict=True
                ):
                    built_map[partition] = record
                    for k, v in lm.items():
                        metrics[k] += v
        else:
            for partition in to_build:
                record, lm = _build_one(partition, connection)
                built_map[partition] = record
                for k, v in lm.items():
                    metrics[k] += v

        for partition in partitions:
            if partition in reused_map:
                installed.append(reused_map[partition])
                metrics["frontier_reused_parts"] += 1
            else:
                installed.append(built_map[partition])
        reused[qualified_name] = set(reused_map)
    return installed, reused, metrics


def _generation_table_hashes(
    connection: duckdb.DuckDBPyConnection,
    database: str,
    row_counts: dict[str, int],
    cold_specs: dict[str, dict],
    parts: list[dict],
) -> dict[str, str]:
    hashes: dict[str, str] = {}
    hot_names: list[str] = []
    for qualified_name in sorted(row_counts):
        if qualified_name in cold_specs:
            records = [
                {
                    "partition": record["partition"],
                    "row_count": record["row_count"],
                    "fingerprint_sha256": record["fingerprint_sha256"],
                }
                for record in parts if record["table"] == qualified_name
            ]
            hashes[qualified_name] = backup_database.canonical_sha256(records)
        else:
            hot_names.append(qualified_name)

    capture_path = _capture_path_for(connection)
    if capture_path is not None and len(hot_names) > 4 and sum(row_counts.get(n, 0) for n in hot_names) >= 50_000:
        # Sort largest hot tables first so workers stay load-balanced.
        ordered = sorted(hot_names, key=lambda n: (-row_counts.get(n, 0), n))
        workers = min(8, len(ordered), max(2, (os.cpu_count() or 2) // 2))
        spill_dir = capture_path.parent

        batches: list[list[str]] = [[] for _ in range(workers)]
        for idx, qname in enumerate(ordered):
            batches[idx % workers].append(qname)

        def _hash_batch(batch: list[str]) -> list[tuple[str, str]]:
            c = _bounded_readonly(
                duckdb.connect(str(capture_path), read_only=True),
                spill_dir, threads=2,
            )
            try:
                db_name = c.execute("SELECT current_database()").fetchone()[0]
                return [
                    (qname, table_logical_sha256(c, db_name, *qname.split(".", 1)))
                    for qname in batch
                ]
            finally:
                c.close()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for pairs in pool.map(_hash_batch, [b for b in batches if b]):
                for qualified_name, digest in pairs:
                    hashes[qualified_name] = digest
    else:
        for qualified_name in hot_names:
            schema, table = qualified_name.split(".", 1)
            hashes[qualified_name] = table_logical_sha256(
                connection, database, schema, table,
            )
    return {k: hashes[k] for k in sorted(hashes)}


def _empty_relation(spec: dict) -> str:
    columns = ", ".join(
        f"CAST(NULL AS {column['type']}) AS {_identifier(column['name'])}"
        for column in spec["columns"]
    )
    return f"SELECT {columns} WHERE FALSE"


def _open_capture_handle(source: Path, wait_s: float) -> duckdb.DuckDBPyConnection:
    """Open the primary read-only, waiting out a short writer (an API POST) for a while."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return duckdb.connect(str(source), read_only=True)
        except duckdb.Error as exc:
            if not engine_db.is_lock_error(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(0.1)  # API writes last milliseconds: take the first gap between them


# The byte copy runs in a child process: DuckDB's read-only handle holds a POSIX fcntl lock on
# the primary, and closing ANY other descriptor this process opened on that file releases it,
# which would let a writer commit in the middle of the capture.
_CAPTURE_COPY_CHILD = r"""
import hashlib, json, os, sys
source, destination = sys.argv[1], sys.argv[2]
digest, size = hashlib.sha256(), 0
with open(source, "rb") as reader, open(destination, "xb") as writer:
    while chunk := reader.read(8 << 20):
        digest.update(chunk)
        writer.write(chunk)
        size += len(chunk)
# No fsync: the copy is a scratch file discarded on any failure, and forcing 12 GB to disk
# here would hold the capture window (and API writers) for a minute or more.
# Read-back verification runs after the exclusive capture window releases (or before WAL replay).
print(json.dumps({"sha256": digest.hexdigest(), "size_bytes": size, "verified": False}))
"""


def _copy_in_child(source: Path, destination: Path) -> dict:
    result = subprocess.run(
        [sys.executable, "-I", "-c", _CAPTURE_COPY_CHILD, str(source), str(destination)],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise SnapshotError(f"capture copy failed: {result.stderr.strip()[-300:]}")
    return json.loads(result.stdout)


def _copy_capture(source: Path, capture: Path) -> dict:
    """Copy the primary's bytes (and a pending WAL, replayed into the copy) for the build.

    The caller holds the read-only capture handle. This process never opens the primary or its
    WAL itself; the child copies them and returns the SHA-256 of the bytes it read and wrote,
    and the primary's storage identity must be the same before and after the copy.
    """
    before = source_storage_identity(source)
    has_wal = before["wal"] is not None
    copied = {"database": _copy_in_child(source, capture)}
    os.chmod(capture, 0o600)
    wal = source.with_name(f"{source.name}.wal")
    copied_wal = capture.with_name(f"{capture.name}.wal")
    if has_wal:
        copied["wal"] = _copy_in_child(wal, copied_wal)
    if source_storage_identity(source) != before:
        raise SnapshotError("the primary changed while it was being captured")
    if copied["database"]["size_bytes"] != before["database"]["size_bytes"]:
        raise SnapshotError("the captured copy's size differs from the primary's")
    if has_wal:
        if _sha256(capture) != copied["database"]["sha256"]:
            raise SnapshotError("captured bytes differ from the bytes read")
        if _sha256(copied_wal) != copied["wal"]["sha256"]:
            raise SnapshotError("captured WAL bytes differ from the bytes read")
        copied["database"]["verified"] = True
        replay = duckdb.connect(str(capture))
        try:
            replay.execute("CHECKPOINT")
        finally:
            replay.close()
        if copied_wal.exists():
            raise SnapshotError("captured copy's WAL was not checkpointed")
    return copied


def _hot_build_memory_limit() -> str:
    """Host-proportional bounded memory cap for hot-generation builds (4GB..16GB, <=25% RAM)."""
    try:
        total_bytes = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        quarter_gb = int(total_bytes // (4 * 1024**3))
        return f"{max(4, min(16, quarter_gb))}GB"
    except (AttributeError, OSError, ValueError):
        return PUBLISH_MEMORY_LIMIT


def _build_hot_database(
    capture: Path, destination: Path, parts: list[dict], cold_specs: dict[str, dict],
) -> None:
    hot_threads = min(4, max(1, (os.cpu_count() or 1) // 4))
    connection = _bounded_readonly(
        duckdb.connect(str(destination), config={
            "storage_compatibility_version": DUCKDB_STORAGE_VERSION,
        }),
        destination.parent,
        threads=hot_threads,
        memory_limit=_hot_build_memory_limit(),
    )
    try:
        connection.execute(
            f"ATTACH {backup_database._sql_string(str(capture))} AS generation_source (READ_ONLY)"
        )
        database = "generation_source"
        object_schemas = {
            row[0]
            for query in (
                "SELECT schema_name FROM duckdb_tables() WHERE database_name=? AND NOT internal",
                "SELECT schema_name FROM duckdb_views() WHERE database_name=? AND NOT internal",
                "SELECT schema_name FROM duckdb_sequences() WHERE database_name=? AND NOT temporary",
            )
            for row in connection.execute(query, [database]).fetchall()
        }
        for schema in sorted(object_schemas - {"main"}):
            connection.execute(f"CREATE SCHEMA {_identifier(schema)}")
        sequences = connection.execute(
            "SELECT schema_name, sequence_name, min_value, max_value, increment_by, "
            "cycle, sql FROM duckdb_sequences() "
            "WHERE database_name=? AND NOT temporary ORDER BY schema_name, sequence_name",
            [database],
        ).fetchall()
        for schema, name, minimum, maximum, increment, cycle, sql in sequences:
            qualified_sequence = _qualified(schema, name)
            start_match = re.search(r"\bSTART\s+(-?\d+)\b", sql)
            if start_match is None:
                raise SnapshotError(f"sequence next value is unavailable: {schema}.{name}")
            next_value = int(start_match.group(1))
            connection.execute(
                f"CREATE SEQUENCE {qualified_sequence} INCREMENT BY {increment} "
                f"MINVALUE {minimum} MAXVALUE {maximum} START {next_value} "
                f"{'CYCLE' if cycle else 'NO CYCLE'}"
            )
        tables = connection.execute(
            "SELECT schema_name, table_name, sql FROM duckdb_tables() "
            "WHERE database_name=? AND NOT internal AND NOT temporary "
            "ORDER BY schema_name, table_name", [database],
        ).fetchall()
        for schema, table, sql in tables:
            connection.execute(sql)
            if f"{schema}.{table}" not in cold_specs:
                connection.execute(
                    f"INSERT INTO {_qualified(schema, table)} SELECT * FROM "
                    f"{_qualified(schema, table, database=database)}"
                )
                if connection.execute(
                    f"SELECT COUNT(*) FROM {_qualified(schema, table)}"
                ).fetchone()[0] >= 500_000:
                    connection.execute("CHECKPOINT")
        for qualified_name, spec in cold_specs.items():
            connection.execute(f"DROP TABLE {_qualified(spec['schema'], spec['table'])}")
            paths = [
                str(destination.parent / record["path"])
                for record in parts if record["table"] == qualified_name
            ]
            relation = _empty_relation(spec) if not paths else (
                "SELECT * FROM read_parquet(["
                + ", ".join(backup_database._sql_string(path) for path in paths)
                + "])"
            )
            connection.execute(
                f"CREATE VIEW {_qualified(spec['schema'], spec['table'])} AS {relation}"
            )
        indexes = connection.execute(
            "SELECT table_name, sql FROM duckdb_indexes() WHERE database_name=? "
            "ORDER BY schema_name, index_name", [database],
        ).fetchall()
        cold_names = {spec["table"] for spec in cold_specs.values()}
        for table, sql in indexes:
            if table not in cold_names:
                connection.execute(sql)
        views = connection.execute(
            "SELECT sql FROM duckdb_views() WHERE database_name=? AND NOT internal "
            "ORDER BY schema_name, view_name", [database],
        ).fetchall()
        for (sql,) in views:
            connection.execute(sql)
        connection.execute("DETACH generation_source")
        connection.execute("CHECKPOINT")
    except duckdb.Error as exc:
        raise SnapshotError(f"hot generation build failed: {exc}") from exc
    finally:
        connection.close()
    os.chmod(destination, 0o400)
    _sync_file(destination)


_LARGE_TABLE_BUCKET_THRESHOLD = 250_000
_LARGE_TABLE_BUCKETS = 16


def _verify_semantic_equality(
    capture: Path, hot: Path, row_counts: dict[str, int], cold_tables: Collection[str],
    parts: Sequence[dict] = (), reused: dict[str, set[str]] | None = None,
) -> dict[str, float | int]:
    """Verify every hot and cold relation, including duplicate and NULL multiplicities.

    ``reused`` partitions keep a published file whose rows ``_verify_append_only_prefix``
    already found equal to this capture, row for row. For those (``cold_tables`` then maps
    each name to its spec) this check proves that the new view reads exactly the recorded
    ``parts`` and that every partition has the capture's row count; all other rows are
    compared here.

    The manifest's legacy cold_verification_seconds times ALL tables; its
    cold_verification_rows counts only cold rows. Keep those schema-v2 keys compatible
    with existing readers; the row counter is not the number of rows this check visits.
    """
    started = time.monotonic()
    capture_sql = backup_database._sql_string(str(capture))
    hot_sql = backup_database._sql_string(str(hot))

    def _open_pair(threads: int = 2) -> duckdb.DuckDBPyConnection:
        c = _bounded_readonly(duckdb.connect(), hot.parent, threads=threads)
        c.execute(f"ATTACH {capture_sql} AS original (READ_ONLY)")
        c.execute(f"ATTACH {hot_sql} AS generation (READ_ONLY)")
        return c

    # Build work items: small/medium tables as whole-table checks, huge tables split
    # into disjoint hash(*) buckets (identical rows always share the exact same hash,
    # preserving duplicate and NULL multiplicities while keeping hash tables in RAM).
    work_items: list[tuple[str, str]] = []  # table, row filter
    source_totals: dict[str, int] = {}
    covered: dict[str, int] = {}
    probe = _open_pair(threads=min(8, os.cpu_count() or 2))
    try:
        for qualified_name in sorted(row_counts):
            schema, table = qualified_name.split(".", 1)
            original = _qualified(schema, table, database="original")
            generation = _qualified(schema, table, database="generation")
            source_count = probe.execute(f"SELECT COUNT(*) FROM {original}").fetchone()[0]
            generation_count = probe.execute(f"SELECT COUNT(*) FROM {generation}").fetchone()[0]
            if source_count != generation_count:
                raise SnapshotError(f"generation differs from source table: {qualified_name}")
            source_totals[qualified_name] = compared = int(source_count)
            scope = "TRUE"
            carried = (reused or {}).get(qualified_name)
            if carried:
                spec = cold_tables[qualified_name]
                source_rows = _partition_rows(probe, spec, original)
                if (
                    _partition_rows(probe, spec, generation) != source_rows
                    or _view_part_paths(probe, spec, "generation") != [
                        str(hot.parent / record["path"])
                        for record in parts if record["table"] == qualified_name
                    ]
                ):
                    raise SnapshotError(f"generation differs from source table: {qualified_name}")
                covered[qualified_name] = sum(source_rows[partition] for partition in carried)
                compared -= covered[qualified_name]
                if not compared:
                    continue
                scope = " OR ".join(
                    _partition_where(spec, partition)
                    for partition in source_rows if partition not in carried
                )
            if compared >= _LARGE_TABLE_BUCKET_THRESHOLD:
                cols = [
                    _identifier(str(r[0]))
                    for r in probe.execute(f"DESCRIBE SELECT * FROM {original}").fetchall()
                ]
                hash_expr = f"hash({', '.join(cols)}) % {_LARGE_TABLE_BUCKETS}"
                for bucket in range(_LARGE_TABLE_BUCKETS):
                    work_items.append(
                        (qualified_name, f"({scope}) AND ({hash_expr}) = {bucket}"))
            else:
                work_items.append((qualified_name, scope))
    except duckdb.Error as exc:
        raise SnapshotError(f"generation equality verification failed: {exc}") from exc
    finally:
        probe.close()

    def _check_batch(batch: list[tuple[str, str]], threads: int) -> dict[str, int]:
        local_covered: dict[str, int] = {}
        c = _open_pair(threads=threads)
        try:
            for qualified_name, where in batch:
                schema, table = qualified_name.split(".", 1)
                original = f"{_qualified(schema, table, database='original')} WHERE {where}"
                generation = f"{_qualified(schema, table, database='generation')} WHERE {where}"
                rows = c.execute(f"SELECT COUNT(*) FROM {original}").fetchone()[0]
                if (
                    rows != c.execute(f"SELECT COUNT(*) FROM {generation}").fetchone()[0]
                    or rows and c.execute(
                        f"SELECT COUNT(*) FROM ((SELECT * FROM {original}) EXCEPT ALL "
                        f"(SELECT * FROM {generation}))"
                    ).fetchone()[0]
                ):
                    raise SnapshotError(f"generation differs from source table: {qualified_name}")
                local_covered[qualified_name] = local_covered.get(qualified_name, 0) + int(rows)
        except duckdb.Error as exc:
            raise SnapshotError(f"generation equality verification failed: {exc}") from exc
        finally:
            c.close()
        return local_covered

    if len(work_items) <= 2 or sum(source_totals.values()) < 50_000:
        checked = [_check_batch(work_items, threads=min(4, os.cpu_count() or 1))]
    else:
        workers = min(8, len(work_items), max(2, (os.cpu_count() or 2) // 2))
        batches: list[list[tuple[str, str]]] = [[] for _ in range(workers)]
        for idx, item in enumerate(work_items):
            batches[idx % workers].append(item)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            checked = list(pool.map(
                lambda b: _check_batch(b, threads=2), [b for b in batches if b]))
    for part_cov in checked:
        for qname, cnt in part_cov.items():
            covered[qname] = covered.get(qname, 0) + cnt

    for qname, total in source_totals.items():
        if covered.get(qname, 0) != total:
            raise SnapshotError(f"generation equality coverage mismatch: {qname}")

    verified_rows = sum(
        source_totals[qname] for qname in cold_tables if qname in source_totals
    )
    return {
        "seconds": time.monotonic() - started,
        "rows": verified_rows,
    }


def _data_commit(repo_root: Path) -> str | None:
    result = subprocess.run(
        ["git", "rev-list", "-1", "HEAD", "--", "data/"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    value = result.stdout.strip()
    return value if result.returncode == 0 and len(value) == 40 else None


def _unique_destination(directory: Path, now: datetime) -> Path:
    stem = now.astimezone(timezone.utc).strftime("market-%Y%m%dT%H%M%S%fZ")
    destination = directory / f"{stem}.duckdb"
    suffix = 1
    while os.path.lexists(destination) or os.path.lexists(destination.with_suffix(".json")):
        destination = directory / f"{stem}-{suffix}.duckdb"
        suffix += 1
    return destination


def _write_manifest(path: Path, manifest: dict) -> None:
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(manifest, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _swap_latest(directory: Path) -> None:
    os.replace(directory / _STAGED_LATEST, directory / LATEST_NAME)
    _sync_directory(directory)


def _discard_staged_generation(directory: Path) -> None:
    """Only the publication mutex holder may retire a never-committed candidate."""
    staged = directory / _STAGED_LATEST
    try:
        target = os.readlink(staged)
    except FileNotFoundError:
        return
    if not SNAPSHOT_PATTERN.fullmatch(target):
        raise SnapshotError("invalid staged generation pointer")
    latest = directory / LATEST_NAME
    if not latest.is_symlink() or os.readlink(latest) != target:
        candidate = directory / target
        candidate.with_suffix(".json").unlink(missing_ok=True)
        candidate.unlink(missing_ok=True)
        _prune_unreachable_payloads(directory)
    staged.unlink()
    _sync_directory(directory)


def _restore_latest(directory: Path, previous: str | None) -> None:
    latest = directory / LATEST_NAME
    if previous is None:
        latest.unlink(missing_ok=True)
        _sync_directory(directory)
        return
    target = directory / previous
    if not target.is_file() or target.is_symlink():
        raise SnapshotError("cannot restore the previous generation pointer")
    temporary = directory / f".{LATEST_NAME}.{secrets.token_hex(8)}.rollback"
    try:
        os.symlink(previous, temporary)
        os.replace(temporary, latest)
        _sync_directory(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _reachable_payloads(directory: Path) -> set[Path]:
    reachable: set[Path] = set()
    for manifest_path in directory.glob("market-*.json"):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if manifest.get("manifest_schema_version") != 2:
            continue
        for record in manifest.get("parts", []):
            if isinstance(record, dict) and isinstance(record.get("path"), str):
                reachable.add(directory / record["path"])
        for records in manifest.get("cohort", {}).values():
            if isinstance(records, dict):
                for record in records.values():
                    if isinstance(record, dict) and isinstance(record.get("path"), str):
                        reachable.add(directory / record["path"])
    return reachable


def _prune_unreachable_payloads(directory: Path) -> None:
    if not _PUBLICATION_LOCK_HELD.get():
        with _publication_window(directory):
            _prune_unreachable_payloads(directory)
        return
    reachable = _reachable_payloads(directory)
    for root_name in ("parts", "blobs"):
        root = directory / root_name
        if not root.exists():
            continue
        for path in sorted(root.rglob("*"), reverse=True):
            if path.is_file() and not path.is_symlink() and path not in reachable:
                path.unlink()
            elif path.is_dir():
                try:
                    path.rmdir()
                except OSError:
                    pass


def _retain_newest(
    directory: Path, keep_previous: int = KEEP_PREVIOUS_SNAPSHOTS, *, previous: Path | None = None,
) -> None:
    """Keep the verified predecessor when known; never retire a pinned generation."""
    if not _PUBLICATION_LOCK_HELD.get():
        with _publication_window(directory):
            _retain_newest(directory, keep_previous, previous=previous)
        return
    # When the pointer rolled back, a failed candidate can sort after the actual
    # predecessor. Only use the filename-based slot if no predecessor was pinned.
    known_previous = previous if keep_previous == 1 else None
    for old in retention_plan(directory, 0 if known_previous is not None else keep_previous).delete:
        if old == known_previous:
            continue
        pin_path = directory / "pins" / f"{old.stem}.lock"
        _mkdir_durable(directory, pin_path.parent)
        with pin_path.open("a+b") as pin:
            try:
                fcntl.flock(pin.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            # The planner discovers candidates by their database path. Keep that entry
            # until last so a killed retirement is retried, not an orphan manifest.
            old.with_suffix(".json").unlink(missing_ok=True)
            pin_path.unlink(missing_ok=True)
            old.unlink(missing_ok=True)
    _prune_unreachable_payloads(directory)
    _sync_directory(directory)


def retention_listing(
    source: Path, keep_previous: int = KEEP_PREVIOUS_SNAPSHOTS,
) -> dict:
    """Describe retention and disk accounting without deleting or opening a database."""
    directory = snapshot_directory(source)
    plan = retention_plan(directory, keep_previous)
    unverified = set(plan.unverified)

    def describe(path: Path) -> dict:
        try:
            size = path.stat().st_size
        except OSError:
            size = None
        return {"snapshot": path.name, "size_bytes": size, "verified": path not in unverified}

    store_dir = Path(source).absolute().parent
    live_gb = resources.live_store_gb(store_dir)
    snapshot_gb = resources.snapshots_gb(store_dir)
    return {
        "status": "dry-run",
        "keep_previous": keep_previous,
        "latest": plan.latest.name if plan.latest is not None else None,
        "keep": [describe(path) for path in plan.keep],
        "delete": [describe(path) for path in plan.delete],
        "store_gb_excluding_snapshots": round(live_gb, 2),
        "store_soft_cap_gb": resources.STORE_SOFT_GB,
        "snapshots_gb": round(snapshot_gb, 2),
        "snapshot_soft_cap_gb": resources.SNAPSHOT_SOFT_GB,
    }


def publish_snapshot(
    repo_root: Path,
    source: Path,
    *,
    now: datetime | None = None,
    held_locks: frozenset[str] = frozenset(),
    min_age_minutes: float | None = None,
    if_changed: bool = False,
    release_lock_fd: int | None = None,
) -> dict:
    """Publish a verified hot/cold generation; retain latest plus one verified generation.

    ``if_changed`` is the publish-on-change timer's mode: it skips successfully when the
    newest generation was captured from the primary's current bytes, and never waits for
    a running publication or producer (it skips instead), so it cannot delay one.

    A producer may pass its held lock's descriptor as ``release_lock_fd``. Keep that
    shared open description locked through capture, unlock it before build, and unlock
    on every early exit. The descriptor itself remains caller-owned.
    """
    released = False

    def release_capture_lock() -> None:
        nonlocal released
        if release_lock_fd is not None and not released:
            # Unlock the shared open-file description, including the parent and tee aliases.
            _unlock_inherited(release_lock_fd)
            released = True

    try:
        repo_root = repo_root.resolve()
        source = source.resolve(strict=True)
        directory = snapshot_directory(source)
        _mkdir_durable(source.parent, directory)
        try:
            with _publication_window(directory, blocking=not if_changed):
                _discard_staged_generation(directory)
                if if_changed:
                    at = now or datetime.now(timezone.utc)
                    skipped = _change_failure_backoff(directory, at) or _unchanged_generation(source, at)
                    if skipped is not None:
                        # A capture survives until the tail's cleanup, even if the
                        # killed process had already committed its new pointer.
                        if any(directory.glob(".capture-*")):
                            _sweep_stale_publication_files(directory)
                        return skipped
                attempt = _change_attempt(directory, now) if if_changed else nullcontext()
                with attempt:
                    return _publish_locked(
                        repo_root, source, directory, now=now, held_locks=held_locks,
                        min_age_minutes=min_age_minutes,
                        capture_wait_s=0.0 if if_changed else CAPTURE_LOCK_WAIT_S,
                        release_capture_lock=release_capture_lock,
                    )
        except PublicationBusy as exc:
            if not if_changed:
                raise
            return {"status": "skipped", "reason": str(exc)}
    finally:
        release_capture_lock()  # also covers missing source, busy publication and early skips


def _write_change_attempt(directory: Path, started_at: str, failed_at: str | None) -> None:
    _write_manifest(directory / PUBLISH_ON_CHANGE_ATTEMPT_FILE,
                    {"started_at": started_at, "failed_at": failed_at})
    _sync_directory(directory)


def _clear_change_attempt(directory: Path) -> None:
    (directory / PUBLISH_ON_CHANGE_ATTEMPT_FILE).unlink(missing_ok=True)
    _sync_directory(directory)


def _change_failure_backoff(directory: Path, at: datetime) -> dict | None:
    try:
        raw = backup_database._read_source_file(
            directory, PUBLISH_ON_CHANGE_ATTEMPT_FILE, "publication attempt",
        )
    except backup_database.SourceFileMissing:
        return None
    except backup_database.BackupError as exc:
        _LOG.warning("Discarding invalid publication attempt state: %s", exc)
        _clear_change_attempt(directory)
        return None
    try:
        state = json.loads(raw)
        started = datetime.fromisoformat(state["started_at"])
        failed = None if state["failed_at"] is None else datetime.fromisoformat(state["failed_at"])
        if started.utcoffset() != timedelta(0) or (
            failed is not None and failed.utcoffset() != timedelta(0)
        ):
            raise ValueError("attempt timestamps must be UTC")
    except (ValueError, TypeError, KeyError) as exc:
        _LOG.warning("Discarding invalid publication attempt state: %s", exc)
        _clear_change_attempt(directory)
        return None
    if failed is None or failed > at:
        # A killed run or a backward clock step leaves no usable time of failure.
        # Re-anchor the full backoff at detection, then let it expire normally.
        failed = at
        _write_change_attempt(directory, started.isoformat(), failed.isoformat())
    retry_at = failed + PUBLISH_ON_CHANGE_FAILURE_BACKOFF
    if at < retry_at:
        return {"status": "skipped", "reason": f"publication failure backoff until {retry_at.isoformat()}"}
    _clear_change_attempt(directory)
    return None


@contextmanager
def _change_attempt(directory: Path, now: datetime | None):
    started = (now or datetime.now(timezone.utc)).isoformat()
    _write_change_attempt(directory, started, None)
    try:
        yield
    except BaseException as exc:
        if isinstance(exc, PublicationBusy):
            _clear_change_attempt(directory)  # normal producer contention never copied data
        else:
            _write_change_attempt(directory, started, (now or datetime.now(timezone.utc)).isoformat())
        raise
    else:
        _clear_change_attempt(directory)


def _unchanged_generation(source: Path, now: datetime) -> dict | None:
    """Publish-on-change's skip decision, or None to publish.

    Skips outside weekday US market hours, when the newest generation was captured from the
    primary's current bytes, when it is younger than ``PUBLISH_ON_CHANGE_MIN_INTERVAL``, or
    when some table's storage changed
    since its capture and every such table is one no reader uses. A busy primary also skips.
    """
    try:
        pin = pin_latest_generation(source)
    except GenerationError:
        return None
    try:
        skipped = {"status": "skipped", "snapshot": pin.info.path.name,
                   "as_of": pin.info.as_of.isoformat()}
        local = now.astimezone(_NEW_YORK)
        if local.weekday() >= 5 or not MARKET_HOURS_ET[0] <= local.time() < MARKET_HOURS_ET[1]:
            return {**skipped, "reason": (
                "outside weekday US market hours: publish-on-change publishes only "
                "09:30-16:00 New York; the nightly and the P15 jobs publish themselves")}
        age = now - pin.info.as_of
        if age < timedelta(0):
            return None  # Repair an impossible capture time even on a quiet primary.
        if pin.info.source_storage_identity == source_storage_identity(source):
            return {**skipped, "reason": (
                "the newest generation was captured from the primary's current bytes")}
        if age < PUBLISH_ON_CHANGE_MIN_INTERVAL:
            return {**skipped, "reason": (
                f"the newest generation is {age.total_seconds() / 60:.0f} minutes old; "
                "publish-on-change publishes at most once every three hours")}
        recorded = _recorded_signatures(snapshot_directory(source), pin.info.generation_id)
        if recorded is None:
            return None
        try:
            probe = duckdb.connect(str(source), read_only=True)
        except duckdb.Error as exc:
            return {**skipped, "reason": f"producer active: {exc}"}
        try:
            current = storage_signatures(probe)
        finally:
            probe.close()
        changed = sorted(name for name in recorded.keys() | current.keys()
                         if recorded.get(name) != current.get(name))
        # Skip only on positive evidence. Equal signatures prove nothing (a checkpoint can
        # reuse freed blocks), so a primary whose identity changed with no signature
        # difference is published.
        if changed and not set(changed) - UNREAD_TABLES:
            return {**skipped, "reason": (
                f"only tables no reader uses changed: {', '.join(changed)}")}
        return None
    finally:
        pin.close()


def storage_signatures(connection: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """Each table's storage layout (row groups, segments, blocks, pending updates), hashed.

    Metadata only: seconds on the full store. A write to a table changes its signature (a
    write still in the WAL included) and leaves every other table's alone. A difference
    proves a change; equality does not prove its absence, because a checkpoint can reuse
    freed blocks.
    """
    database = connection.execute("SELECT current_database()").fetchone()[0]
    tables = connection.execute(
        "SELECT schema_name, table_name FROM duckdb_tables() "
        "WHERE database_name=? AND NOT internal ORDER BY 1, 2", [database],
    ).fetchall()
    signatures = {}
    for schema, table in tables:
        rows = connection.execute(
            "SELECT row_group_id, column_name, column_id, column_path, segment_id, "
            "segment_type, count, compression, stats, has_updates, persistent, block_id, "
            "block_offset "
            "FROM pragma_storage_info(?) ORDER BY ALL", [_qualified(schema, table)],
        ).fetchall()
        signatures[f"{schema}.{table}"] = hashlib.sha256(
            json.dumps(rows, default=str).encode()
        ).hexdigest()
    return signatures


def _recorded_signatures(directory: Path, generation_id: str | None) -> dict[str, str] | None:
    try:
        recorded = json.loads((directory / STORAGE_SIGNATURES_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(recorded, dict) or recorded.get("generation_id") != generation_id:
        return None
    signatures = recorded.get("signatures")
    return signatures if isinstance(signatures, dict) else None


def _sweep_stale_publication_files(directory: Path) -> list[str]:
    """Remove what a killed publication left behind; the caller holds the publication lock.

    A publication's scratch files live only while it runs, and cleanup runs in its
    `finally`: the capture copy (`.capture-*.duckdb` and its WAL, about the store's size),
    every `.*.tmp` it writes before an atomic rename (generation, manifest, pointer, cold part
    `.parts/.*.parquet.tmp`, blob `blobs/*/.*.tmp`), and DuckDB's spill files. SIGKILL, the
    OOM killer or a power loss skip that, so every publication first removes them: with the
    lock held, no other publication can own one.
    """
    removed = []
    for path in directory.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(directory)
        name = path.name
        stale = (
            (len(relative.parts) == 1 and name.startswith(".capture-")
             and name.endswith((".duckdb", ".duckdb.wal")))
            or (name.startswith(".") and name.endswith(".tmp"))
            or (len(relative.parts) == 1 and name.startswith(".market-")
                and name.endswith(".tmp.wal"))
            or relative.parts[0] == SPILL_DIRECTORY
        )
        if stale:
            path.unlink(missing_ok=True)
            removed.append(relative.as_posix())
    return removed


def _terminate(signum, _frame) -> None:
    """SIGTERM (systemd's stop and timeout signal) unwinds like an error, so `finally` runs."""
    raise SystemExit(128 + signum)


def _publish_locked(
    repo_root: Path,
    source: Path,
    directory: Path,
    *,
    now: datetime | None,
    held_locks: frozenset[str],
    min_age_minutes: float | None,
    capture_wait_s: float = CAPTURE_LOCK_WAIT_S,
    release_capture_lock: Callable[[], None] | None = None,
) -> dict:
    _sweep_stale_publication_files(directory)
    checked_at = datetime.now(timezone.utc)
    started = time.monotonic()
    previous_pin = None
    try:
        previous_pin = pin_latest_generation(source)
    except GenerationError:
        pass
    if min_age_minutes is not None:
        if not math.isfinite(min_age_minutes) or min_age_minutes < 0:
            if previous_pin is not None:
                previous_pin.close()
            raise SnapshotError("minimum snapshot age must be a non-negative number")
        if previous_pin is not None and (
            checked_at - timedelta(minutes=min_age_minutes) < previous_pin.info.as_of <= checked_at
        ):
            try:
                fresh_pin = pin_latest_generation(source, newer_than_database=True)
            except GenerationError:
                pass
            else:
                latest = fresh_pin.info
                fresh_pin.close()
                previous_pin.close()
                age_minutes = max(0.0, (checked_at - latest.as_of).total_seconds() / 60)
                return {
                    "status": "skipped",
                    "reason": (
                        f"latest snapshot is {age_minutes:.1f} minutes old; "
                        f"minimum age is {min_age_minutes:g} minutes"
                    ),
                    "snapshot": latest.path.name,
                    "as_of": latest.as_of.isoformat(),
                }
    previous_target = None
    try:
        previous_target = os.readlink(directory / LATEST_NAME)
    except OSError:
        pass
    destination = _unique_destination(directory, now or datetime.now(timezone.utc))
    temporary = directory / f".{destination.name}.{secrets.token_hex(8)}.tmp"
    manifest_path = destination.with_suffix(".json")
    captured = False
    capture = directory / f".capture-{destination.stem}.{secrets.token_hex(8)}.duckdb"
    try:
        # Renaming this same link to latest is the commit. Its survival therefore
        # identifies *unpublished* files without relying on filename or clock order.
        os.symlink(destination.name, directory / _STAGED_LATEST)
        _sync_directory(directory)
        lock_started = time.monotonic()
        with backup_database._exclusive_backup_window(repo_root, skip_locks=held_locks):
            # Checked inside the window, so a backup cannot spend the same free space. The
            # capture copies the primary, and a generation rewrites the hot part and appends
            # cold parts: twice the database size is the conservative bound.
            try:
                store_limits.require_free_space(
                    directory, purpose="publish a store snapshot",
                    need_bytes=2 * store_limits.file_bytes(source),
                )
            except store_limits.DiskSpaceError as exc:
                raise SnapshotError(str(exc)) from exc
            # The capture window: producer locks plus a read-only handle that keeps API
            # writers out only while the file bytes are copied (seconds, not the build).
            source_connection = _bounded(
                _open_capture_handle(source, capture_wait_s), directory,
            )
            try:
                source_database = source_connection.execute(
                    "SELECT current_database()"
                ).fetchone()[0]
                snapshot = backup_database.database_snapshot(
                    source_connection, source_database, include_content=False,
                )
                schema_identity = engine_db.require_compatible_database_schema(source_connection)
                captured_cohort = _capture_cohort(repo_root, snapshot)
                signatures = storage_signatures(source_connection)
                copied_capture = _copy_capture(source, capture)
                # Identify the primary while the handle still excludes writers (finding 4).
                storage_identity = source_storage_identity(source)
                as_of = datetime.now(timezone.utc)
            finally:
                source_connection.close()
        if release_capture_lock is not None:
            release_capture_lock()
        captured = True
        writer_lock_seconds = time.monotonic() - lock_started
        if (
            isinstance(copied_capture, dict)
            and isinstance(copied_capture.get("database"), dict)
            and copied_capture["database"].get("verified") is False
        ):
            if _sha256(capture) != copied_capture["database"]["sha256"]:
                raise SnapshotError("captured bytes differ from the bytes read")
        capture_connection = _bounded_readonly(
            duckdb.connect(str(capture), read_only=True), directory,
        )
        try:
            capture_database = capture_connection.execute(
                "SELECT current_database()"
            ).fetchone()[0]
            if backup_database.database_snapshot(
                capture_connection, capture_database, include_content=False,
            ) != snapshot:
                raise SnapshotError("captured copy differs from the primary it copied")
            previous_parts = () if previous_pin is None else previous_pin.info.parts
            cold_specs = _cold_specs(capture_connection)
            unchanged = _verify_append_only_prefix(
                capture_connection,
                None if previous_pin is None else previous_pin.info,
                snapshot["row_counts"],
                cold_specs,
            )
            parts, reused, cold_metrics = _install_cold_parts(
                capture_connection, directory, previous_parts, unchanged, cold_specs,
            )
            snapshot["table_sha256"] = _generation_table_hashes(
                capture_connection, capture_database, snapshot["row_counts"],
                cold_specs, parts,
            )
        finally:
            capture_connection.close()
        _build_hot_database(capture, temporary, parts, cold_specs)
        equality_metrics = _verify_semantic_equality(
            capture, temporary, snapshot["row_counts"], cold_specs, parts, reused,
        )
        cohort = _install_cohort(directory, captured_cohort)
        hot_sha256 = _sha256(temporary)
        body = {
            "manifest_schema_version": 2,
            "schema_version": 1,
            "sha256": hot_sha256,
            "duckdb_version": duckdb.__version__,
            "generation_id": destination.stem,
            "snapshot": destination.name,
            "source_database": str(source.relative_to(repo_root)),
            "source_data_commit": _data_commit(repo_root),
            "source_storage_identity": storage_identity,
            "as_of": as_of.isoformat(),
            **schema_identity,
            "hot_database": {
                "path": destination.name,
                "size_bytes": temporary.stat().st_size,
                "sha256": hot_sha256,
            },
            "row_counts": snapshot["row_counts"],
            "source_snapshot": snapshot,
            "parts": parts,
            "cold_tables": cold_specs,
            "cohort": cohort,
            "metrics": {
                "wall_seconds": time.monotonic() - started,
                "writer_lock_seconds": writer_lock_seconds,
                "hot_size_bytes": temporary.stat().st_size,
                "cold_part_bytes": sum(record["size_bytes"] for record in parts),
                "new_cold_part_bytes": cold_metrics["new_bytes"],
                "cold_bytes_read": cold_metrics["read_bytes"],
                "cold_bytes_serialized": cold_metrics["serialized_bytes"],
                "cold_copy_operations": cold_metrics["copy_operations"],
                "cold_frontier_reused_parts": cold_metrics["frontier_reused_parts"],
                "cold_verification_rows": equality_metrics["rows"],
                "cold_verification_seconds": equality_metrics["seconds"],
            },
        }
        manifest = {**body, "manifest_sha256": backup_database.canonical_sha256(body)}
        os.replace(temporary, destination)
        _write_manifest(manifest_path, manifest)
        _sync_directory(directory)
        verified = verified_snapshot_file(destination)
        if verified is None or verified.generation_id != destination.stem:
            raise SnapshotError("staged generation failed byte verification")
        _swap_latest(directory)
        try:
            with pin_latest_generation(source) as info:
                if info.generation_id != destination.stem:
                    raise GenerationError("published pointer did not resolve to the new generation")
        except GenerationError:
            _restore_latest(directory, previous_target)
            raise
        try:
            resources.write_text_atomic(directory / STORAGE_SIGNATURES_FILE, json.dumps(
                {"generation_id": destination.stem, "signatures": signatures},
                sort_keys=True,
            ))
        except OSError:
            pass  # publish-on-change then publishes at its next slot instead of comparing
        previous = None
        if previous_pin is not None:
            previous = previous_pin.info.path
            previous_pin.close()
            previous_pin = None
        _retain_newest(directory, previous=previous)
        return manifest
    except (
        OSError, ValueError, duckdb.Error, GenerationError, backup_database.BackupError,
        engine_db.SchemaMigrationRequired,
    ) as exc:
        if not captured and ("active process holds" in str(exc) or engine_db.is_lock_error(exc)):
            raise PublicationBusy(f"producer active: {exc}") from exc
        raise SnapshotError(str(exc)) from exc
    finally:
        if previous_pin is not None:
            previous_pin.close()
        temporary.unlink(missing_ok=True)
        capture.unlink(missing_ok=True)
        capture.with_name(f"{capture.name}.wal").unlink(missing_ok=True)
        _discard_staged_generation(directory)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--source", type=Path, default=DEFAULT_DB)
    parser.add_argument(
        "--min-age-minutes",
        type=float,
        default=None,
        metavar="N",
        help="skip successfully when the latest snapshot is newer than N minutes",
    )
    parser.add_argument(
        "--retention-dry-run",
        action="store_true",
        help="list what retention would keep and delete, and the disk accounting; "
        "publishes and deletes nothing",
    )
    parser.add_argument(
        "--if-changed",
        action="store_true",
        help="publish-on-change: publish only on weekdays 09:30-16:00 New York, and skip "
        "when the newest generation matches the primary, is younger than 175 minutes, or "
        "differs only in tables no reader uses, or when a publication or producer is running",
    )
    parser.add_argument(
        "--held-lock",
        action="append",
        default=[],
        choices=backup_database.LOCK_FILES,
        help="producer lock already inherited by this process",
    )
    parser.add_argument("--release-lock-fd", type=int, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        signal.signal(signal.SIGTERM, _terminate)
        repo_root = args.repo_root.resolve()
        source = args.source if args.source.is_absolute() else repo_root / args.source
        if args.retention_dry_run:
            print(json.dumps(retention_listing(source), sort_keys=True))
            return 0
        try:
            result = publish_snapshot(
                repo_root,
                source,
                held_locks=frozenset(args.held_lock),
                min_age_minutes=args.min_age_minutes,
                if_changed=args.if_changed,
                release_lock_fd=args.release_lock_fd,
            )
        except SnapshotError as exc:
            print(json.dumps({"status": "failed", "reason": str(exc)}, sort_keys=True))
            return 1
        if result.get("status") == "skipped":
            print(json.dumps(result, sort_keys=True))
        else:
            print(json.dumps({"status": "published", **result}, sort_keys=True))
        return 0
    finally:
        if args.release_lock_fd is not None:
            _unlock_inherited(args.release_lock_fd)


if __name__ == "__main__":
    sys.exit(main())
