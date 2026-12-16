"""Compose the read-only operational and prospective-evidence `/meta` payload."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import TypeVar

import duckdb

from engine.lib.util import table_exists

from . import (
    driver_monitor,
    e1_forward_status,
    exposure_monitor,
    forward_contracts,
    friday_postflight,
    invariants_status,
    liquidity_monitor,
    market_health,
    market_read_models,
    meta_snapshot,
    miner_monitor,
    nightly_monitor,
    queue_monitor,
    schedule_contract,
    scheduler_monitor,
    sector_forward_status,
    source_control,
    sweep_monitor,
    walkforward_evidence,
    walkforward_recovery,
    xs_forward_status,
)
from .read_model_utils import (
    require_public_nonempty_string,
    require_public_nonnegative_integer,
    require_public_ticker,
)

log = logging.getLogger(__name__)
T = TypeVar("T")
PRICE_QUARANTINE_LIMIT = 100
PRICE_QUARANTINE_DETAIL_MAX_CHARS = 1_024
# Short-TTL cache for `/meta` projections over immutable snapshot generations.
# Invalidates immediately whenever the served generation, `_meta.json`, or any
# host/forward sidecar file changes; TTL bounds host-probe staleness (cron/git/logs).
META_CACHE_TTL_SECONDS = 20.0
_META_CACHE_LOCK = Lock()
_META_CACHE: tuple[tuple, float, dict] | None = None
PUBLIC_META_FIELDS = (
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
)
PUBLIC_DRIVER_FIELDS = (
    "status",
    "name",
    "started_at",
    "finished_at",
    "exit_code",
    "stage",
    "reason",
    "lock_held",
    "expected_at",
    "expected_name",
    "previous_status",
    "refresh_job_count",
    "refresh_job_counts",
    "refresh_started_at",
    "refreshed_at",
    "recovery_job_count",
    "recovery_job_counts",
    "recovery_started_at",
    "recovered_at",
)


def _optional(name: str, project: Callable[[], T], fallback: T) -> T:
    """Keep one optional monitor defect from hiding all operational status."""
    try:
        return project()
    except Exception:  # Optional monitors must fail closed in isolation.
        log.exception("optional /meta projection failed: %s", name)
        return fallback


def _public_snapshot(meta_json: dict, meta_file: dict) -> tuple[dict, dict]:
    """Hide producer bookkeeping and local paths from the public projection."""
    status = {"status": meta_file["status"]}
    if "reason" in meta_file:
        status["reason"] = meta_file["reason"]
    if status["status"] != "ok":
        return {}, status
    try:
        return meta_snapshot.public_summary(meta_json), status
    except (TypeError, ValueError) as exc:
        log.warning("metadata snapshot summary validation failed", exc_info=exc)
        return {}, {"status": "invalid", "reason": "malformed-summary"}


def _public_driver(status: dict | None) -> dict | None:
    """Allowlist reviewed driver fields after internal reconciliation."""
    if status is None:
        return None
    return {field: status[field] for field in PUBLIC_DRIVER_FIELDS if field in status}


def _public_meta(payload: dict) -> dict:
    """Allowlist reviewed top-level fields after composing internal projections."""
    return {field: payload[field] for field in PUBLIC_META_FIELDS}


def _public_walkforward_status(status: dict) -> dict:
    """Sanitize the driver member while preserving sparse failure isolation."""
    public = dict(status)
    if "weekly_walkforward" in public:
        public["weekly_walkforward"] = _public_driver(public["weekly_walkforward"])
    return public


def _validate_price_quarantine_row(row: dict) -> None:
    require_public_ticker(row["ticker"])
    reason = require_public_nonempty_string(row["reason"], "price quarantine reason")
    evidence = require_public_nonempty_string(row["evidence"], "price quarantine evidence")
    if len(reason) > PRICE_QUARANTINE_DETAIL_MAX_CHARS:
        raise ValueError("public price quarantine reason is oversized")
    if len(evidence) > PRICE_QUARANTINE_DETAIL_MAX_CHARS:
        raise ValueError("public price quarantine evidence is oversized")
    if type(row["confirmed_at"]) is not datetime:
        raise ValueError("public price quarantine confirmation time is invalid")
    if type(row["detail_truncated"]) is not bool:
        raise ValueError("public price quarantine truncation state is invalid")
    if row["detail_truncated"] and not (
        len(reason) == PRICE_QUARANTINE_DETAIL_MAX_CHARS
        or len(evidence) == PRICE_QUARANTINE_DETAIL_MAX_CHARS
    ):
        raise ValueError("public price quarantine truncation state does not reconcile")


def _price_quarantines(con: duckdb.DuckDBPyConnection) -> dict:
    """Return bounded active-quarantine details with an exact complete count."""
    if not table_exists(con, "price_quarantine"):
        quarantine_rows = []
        matching_count = 0
    else:
        cursor = con.execute(
            "WITH matching AS ("
            "SELECT CAST(ticker AS VARCHAR) AS ticker, "
            "LEFT(CAST(reason AS VARCHAR), ?) AS reason, "
            "LEFT(CAST(evidence AS VARCHAR), ?) AS evidence, confirmed_at, "
            "LENGTH(CAST(reason AS VARCHAR)) > ? "
            "OR LENGTH(CAST(evidence AS VARCHAR)) > ? AS detail_truncated, "
            "COUNT(*) OVER () AS _matching_count FROM price_quarantine "
            "WHERE status = 'active'"
            ") SELECT * FROM matching ORDER BY ticker LIMIT ?",
            [
                PRICE_QUARANTINE_DETAIL_MAX_CHARS,
                PRICE_QUARANTINE_DETAIL_MAX_CHARS,
                PRICE_QUARANTINE_DETAIL_MAX_CHARS,
                PRICE_QUARANTINE_DETAIL_MAX_CHARS,
                PRICE_QUARANTINE_LIMIT,
            ],
        )
        columns = [column[0] for column in cursor.description]
        quarantine_rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
        matching_count = (
            require_public_nonnegative_integer(quarantine_rows[0].pop("_matching_count"))
            if quarantine_rows
            else 0
        )
        for row in quarantine_rows[1:]:
            row.pop("_matching_count")
        for row in quarantine_rows:
            _validate_price_quarantine_row(row)
            confirmed_at = row["confirmed_at"]
            row["confirmed_at"] = confirmed_at.replace(tzinfo=timezone.utc).isoformat()
    return {
        "price_quarantines": quarantine_rows,
        "price_quarantines_limit": PRICE_QUARANTINE_LIMIT,
        "price_quarantines_matching_count": matching_count,
        "price_quarantines_truncated": matching_count > PRICE_QUARANTINE_LIMIT,
    }


def _host_status(data_dir: Path, snapshot_sha256: str | None = None) -> dict:
    return {
        "scheduler": _optional(
            "scheduler",
            scheduler_monitor.status,
            scheduler_monitor.invalid_status("projection-error"),
        ),
        "friday_postflight": _optional(
            "friday_postflight",
            lambda: friday_postflight.status(data_dir.parent / "logs" / "friday-postflight.json"),
            friday_postflight.invalid_status("projection-error"),
        ),
        "source_control": _optional(
            "source_control",
            source_control.status,
            source_control.invalid_status(),
        ),
        # Written hourly by the ops digest's read-only probe; /meta never probes the host.
        "schedule_contract": _optional(
            "schedule_contract",
            lambda: schedule_contract.public_status(
                data_dir.parent / "logs" / "ops" / "schedule-contract.json"
            ),
            schedule_contract.invalid_status(),
        ),
        # Shadow result the ops digest writes when the published snapshot changes.
        "invariants": _optional(
            "invariants",
            lambda: invariants_status.public_status(
                data_dir.parent / "logs" / "ops" / "invariants.json",
                current_sha256=snapshot_sha256,
            ),
            invariants_status.invalid_status(),
        ),
    }


@contextmanager
def _cohort_nightly_inputs(
    con: duckdb.DuckDBPyConnection, meta_json: dict
) -> Iterator[tuple[dict, Path | None]]:
    """Materialize the served snapshot's own operational data cohort when available.

    Validating a pinned snapshot against its own cohort prevents transient `league.csv`
    mismatches when a writer (such as `run_p15_scoring.sh`) updates reports on disk
    before `publish_snapshot` finishes publishing the matching generation.
    """
    info = getattr(con, "generation_info", None)
    snap_path = getattr(info, "path", None)
    cohort = getattr(info, "cohort", None)
    artifacts = cohort.get("operational_artifacts") if isinstance(cohort, dict) else None
    if not isinstance(snap_path, Path) or not isinstance(artifacts, dict):
        yield meta_json, None
        return
    if "data/reports/league.csv" not in artifacts or "data/reports/league.md" not in artifacts:
        yield meta_json, None
        return
    snap_dir = snap_path.parent
    with tempfile.TemporaryDirectory(prefix="meta-cohort-") as tmp:
        cohort_data_dir = Path(tmp)
        copied = False
        for rel_key, record in artifacts.items():
            if not isinstance(rel_key, str) or not isinstance(record, dict):
                continue
            rel_path = Path(rel_key)
            if (
                rel_path.is_absolute()
                or ".." in rel_path.parts
                or len(rel_path.parts) < 2
                or rel_path.parts[0] != "data"
            ):
                continue
            blob_rel = record.get("path")
            if not isinstance(blob_rel, str) or not blob_rel:
                continue
            blob_path = snap_dir / blob_rel
            try:
                if blob_path.is_symlink() or not blob_path.is_file():
                    continue
                target = cohort_data_dir.joinpath(*rel_path.parts[1:])
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(blob_path, target)
                copied = True
            except OSError:
                yield meta_json, None
                return
        if (
            not copied
            or not (cohort_data_dir / "reports" / "league.csv").is_file()
            or not (cohort_data_dir / "reports" / "league.md").is_file()
        ):
            yield meta_json, None
            return
        effective_meta = meta_json
        cohort_meta_path = cohort_data_dir / "_meta.json"
        if cohort_meta_path.is_file():
            loaded_meta, loaded_state = meta_snapshot.load(cohort_meta_path)
            if loaded_state.get("status") == "ok":
                effective_meta = loaded_meta
        yield effective_meta, cohort_data_dir


def _nightly_evidence(
    con: duckdb.DuckDBPyConnection,
    meta_json: dict,
    drivers: dict,
    latest,
) -> dict:
    invalid = {"status": "invalid", "reason": "projection-error"}

    def nightly_status() -> dict:
        with _cohort_nightly_inputs(con, meta_json) as (effective_meta, cohort_data_dir):
            if cohort_data_dir is None:
                status = nightly_monitor.evidence_status(
                    effective_meta, drivers["nightly"], con, latest
                )
            else:
                status = nightly_monitor.evidence_status(
                    effective_meta, drivers["nightly"], con, latest, data_dir=cohort_data_dir
                )
        for field in (
            "screened",
            "passing",
            "new_today",
            "active_portfolios",
            "portfolios_with_equity",
        ):
            if field in status:
                require_public_nonnegative_integer(status[field])
        return status

    return {
        "nightly_evidence": _optional(
            "nightly_evidence",
            nightly_status,
            invalid,
        ),
        "miner_evidence": _optional(
            "miner_evidence",
            lambda: miner_monitor.evidence_status(meta_json, con),
            invalid,
        ),
        "sweep_evidence": _optional(
            "sweep_evidence",
            lambda: sweep_monitor.evidence_status(con),
            invalid,
        ),
        "liquidity_evidence": _optional(
            "liquidity_evidence",
            lambda: liquidity_monitor.evidence_status(
                meta_json, drivers["weekly_liquidity"], con, latest
            ),
            invalid,
        ),
    }


def _walkforward_status(con: duckdb.DuckDBPyConnection, drivers: dict) -> dict:
    weekly = _optional(
        "weekly_walkforward",
        lambda: walkforward_recovery.reconcile_driver_status(drivers["weekly_walkforward"], con),
        drivers["weekly_walkforward"],
    )
    evidence = _optional(
        "walkforward_evidence",
        lambda: walkforward_evidence.evidence_status(con, recovery_status=weekly),
        {"status": "invalid", "reason": "projection-error"},
    )
    return {"weekly_walkforward": weekly, "walkforward_evidence": evidence}


def _forward_status(con: duckdb.DuckDBPyConnection, data_dir: Path, latest) -> dict:
    invalid = forward_contracts.invalid_status()
    forward_dir = data_dir / "reports" / "forward"
    return {
        "forward_review": _optional(
            "forward_review",
            lambda: sector_forward_status.status(forward_dir / "sector_momentum.json", latest, con),
            invalid,
        ),
        "xs_forward_review": _optional(
            "xs_forward_review",
            lambda: xs_forward_status.status(forward_dir / "xs_momentum_12_1.json", latest, con),
            invalid,
        ),
        "e1_forward": _optional(
            "e1_forward",
            lambda: e1_forward_status.status(con, latest),
            invalid,
        ),
    }


def _file_signature(path: Path) -> tuple:
    try:
        st = os.lstat(path)
    except OSError:
        return (str(path), None)
    return (
        str(path),
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
        st.st_mode,
    )


def _connection_cache_key(con: duckdb.DuckDBPyConnection) -> tuple | None:
    info = getattr(con, "generation_info", None)
    if info is not None:
        return (
            "generation",
            str(getattr(info, "path", "")),
            getattr(info, "generation_id", None),
            getattr(info, "sha256", None),
        )
    if isinstance(con, duckdb.DuckDBPyConnection):
        try:
            mode = con.execute("SELECT current_setting('access_mode')").fetchone()
            row = con.execute(
                "SELECT path FROM duckdb_databases() WHERE database_name = current_database()"
            ).fetchone()
        except duckdb.Error:
            return None
        if mode and str(mode[0]).upper() == "READ_ONLY" and row and row[0]:
            db_file = Path(str(row[0]))
            return (
                "readonly-file",
                str(db_file.resolve(strict=False)),
                _file_signature(db_file),
                _file_signature(db_file.with_name(f"{db_file.name}.wal")),
            )
    return None


def _cache_key(
    con: duckdb.DuckDBPyConnection, meta_path: Path, data_dir: Path
) -> tuple | None:
    db_key = _connection_cache_key(con)
    if db_key is None:
        return None
    repo_dir = data_dir.parent
    logs_dir = repo_dir / "logs"
    reports_dir = data_dir / "reports"
    forward_dir = reports_dir / "forward"
    return (
        db_key,
        str(data_dir),
        _file_signature(meta_path),
        _file_signature(logs_dir / "friday-postflight.json"),
        _file_signature(logs_dir / "ops" / "schedule-contract.json"),
        _file_signature(logs_dir / "ops" / "invariants.json"),
        _file_signature(forward_dir / "sector_momentum.json"),
        _file_signature(forward_dir / "xs_momentum_12_1.json"),
        _file_signature(reports_dir / "experiments" / "e1-spy-monday-forward.json"),
        _file_signature(reports_dir / "league.md"),
        _file_signature(reports_dir / "league.csv"),
        _file_signature(data_dir / "screens" / "latest.md"),
        _file_signature(repo_dir / "server" / "collection-policy.json"),
    )


def reset_cache() -> None:
    """Clear the in-memory `/meta` projection cache."""
    global _META_CACHE
    with _META_CACHE_LOCK:
        _META_CACHE = None


def _compute_projection(
    con: duckdb.DuckDBPyConnection, *, meta_path: Path, data_dir: Path
) -> dict:
    meta_json, meta_file = meta_snapshot.load(meta_path)
    public_meta, public_meta_file = _public_snapshot(meta_json, meta_file)
    drivers = driver_monitor.driver_statuses()
    latest = market_read_models.latest_prices_date(con)
    market_freshness = market_health.freshness(latest)
    internal = {
        "meta": public_meta,
        "meta_file": public_meta_file,
        "latest_prices_date": latest,
        # Compatibility field for existing consumers; market_freshness is the
        # authoritative health signal because calendar days include closures.
        "freshness_days": market_freshness["calendar_days"],
        "market_freshness": market_freshness,
        "price_verification": market_health.price_verification(
            meta_json, latest, drivers["nightly"]
        ),
        # The Saturday full-universe pass, on its own key and weekly cadence.
        "full_price_verification": market_health.full_universe_verification(meta_json, latest),
        "queue": queue_monitor.status(con),
        **_nightly_evidence(con, meta_json, drivers, latest),
        "stale_exposure": exposure_monitor.status(con, latest),
        **_price_quarantines(con),
        **_host_status(data_dir, getattr(getattr(con, "generation_info", None), "sha256", None)),
        "nightly": _public_driver(drivers["nightly"]),
        "weekly_verify": _public_driver(drivers["weekly_verify"]),
        "weekly_sweeps": _public_driver(drivers["weekly_sweeps"]),
        "weekly_liquidity": _public_driver(drivers["weekly_liquidity"]),
        **_public_walkforward_status(_walkforward_status(con, drivers)),
        **_forward_status(con, data_dir, latest),
    }
    return _public_meta(internal)


def project(con: duckdb.DuckDBPyConnection, *, meta_path: Path, data_dir: Path) -> dict:
    """Build one coherent `/meta` response from read-only monitor projections."""
    global _META_CACHE
    ttl = META_CACHE_TTL_SECONDS
    key = _cache_key(con, meta_path, data_dir) if ttl > 0 else None
    if key is not None:
        now = time.monotonic()
        with _META_CACHE_LOCK:
            cached = _META_CACHE
            if cached is not None and cached[0] == key and now < cached[1]:
                return deepcopy(cached[2])
    payload = _compute_projection(con, meta_path=meta_path, data_dir=data_dir)
    if key is not None:
        with _META_CACHE_LOCK:
            _META_CACHE = (key, time.monotonic() + ttl, deepcopy(payload))
    return payload
