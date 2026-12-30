#!/usr/bin/env python3
"""Create or verify a transactionally consistent local recovery bundle."""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import duckdb

from engine.lib import store_limits
from engine.lib.provenance import canonical_sha256
from engine.lib.resources import write_text_atomic
from engine.lib.settings import DATA_DIR, DEFAULT_DB, DUCKDB_STORAGE_VERSION, REPO_ROOT
from engine.lib.snapshots import (
    CURRENT_SCHEMA_ID,
    GenerationError,
    SchemaIdentityError,
    SnapshotInfo,
    pin_latest_generation,
    require_compatible_schema,
    sequence_state,
    table_logical_sha256,
)
from server import nightly_monitor
from server.driver_monitor import DRIVER_SCHEDULES
from server.file_utils import MAX_OPERATIONAL_FILE_BYTES
from server.json_utils import load_object, loads_object
from tools import release_manifest

SCHEMA_VERSION = 3
GENERATION_SCHEMA_VERSION = 4
SUPPORTED_SCHEMA_VERSIONS = frozenset({1, 2, SCHEMA_VERSION, GENERATION_SCHEMA_VERSION})
DATABASE_FILENAME = "market.duckdb"
MANIFEST_FILENAME = "manifest.json"
REQUIRED_TABLES = frozenset(
    {"prices", "jobs", "portfolios", "sim_orders", "sim_fills", "sim_equity"}
)
EVIDENCE_FILES = release_manifest.PROSPECTIVE_EVIDENCE_FILES
LOCK_FILES = tuple(
    sorted(
        {row[3] for row in DRIVER_SCHEDULES}
        | {
            ".agent-shadow.lock",
            "store/.agent-fault-drill.lock",
            ".queue-drain.lock",
            ".backup.lock",
            "data/_meta.json.lock",
            "store/agent-shadow-control.json.lock",
        }
    )
)
V1_MANIFEST_FIELDS = {
    "schema_version",
    "created_at",
    "source_database",
    "database",
    "prospective_evidence",
    "release_identity",
}
V2_MANIFEST_FIELDS = V1_MANIFEST_FIELDS | {"operational_artifacts"}
V3_MANIFEST_FIELDS = V2_MANIFEST_FIELDS | {"operational_controls"}
V4_MANIFEST_FIELDS = V3_MANIFEST_FIELDS | {"generation"}
GENERATION_FIELDS = {
    "generation_id", "manifest_sha256", "as_of", "database_schema_id",
    "catalog_sha256",
}
RELEASE_IDENTITY_FIELDS = {
    "status",
    "release_eligible",
    "manifest_sha256",
    "git_sha",
    "working_tree_sha256",
    "research_runtime",
}
DATABASE_FIELDS = {"filename", "size_bytes", "sha256", "snapshot"}
SNAPSHOT_FIELDS = {
    "schema_sha256",
    "table_count",
    "view_count",
    "index_count",
    "row_counts",
    "latest_price_date",
    "job_states",
    "active_portfolio_count",
    "active_portfolios_sha256",
    "sequence_state",
    "table_sha256",
}
# The first schema-v1 bundle predates index_count. Keep it verifiable while
# requiring every newly emitted field to have a strict type.
PRE_GENERATION_SNAPSHOT_FIELDS = SNAPSHOT_FIELDS - {"sequence_state", "table_sha256"}
LEGACY_SNAPSHOT_FIELDS = PRE_GENERATION_SNAPSHOT_FIELDS - {"index_count"}
EVIDENCE_RECORD_FIELDS = {"bundle_path", "size_bytes", "sha256"}
OPERATIONAL_STATIC_FILES = (
    "data/_meta.json",
    "logs/friday-postflight.json",
    "data/screens/latest.md",
    "data/reports/league.md",
    "data/reports/league.csv",
)
# Match the board's bounded metadata contract without widening other artifacts.
MAX_META_SNAPSHOT_BYTES = 8 * 1024 * 1024
OPTIONAL_OPERATIONAL_CONTROL_FILES = ("store/agent-shadow-control.json",)
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
GIT_SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
RENAME_NOREPLACE = 1
_STAGING_ATTR = "user.engine-backup-staging-v1"
_NO_STAGING_ATTR = {errno.ENODATA, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM}
MIN_FREE_BYTES = 70 * 1024**3
CURRENT_DATABASE_SCHEMA_ID = CURRENT_SCHEMA_ID

# Interface owned here and implemented by the private trading-data exporter.
# The exporter must preserve these identities, fingerprint complete immutable
# partitions, bound comparison to changed partitions, and still prove the final
# restored database checksum after a shallow fetch of the exact remote commit.
REMOTE_RESTORE_INTERFACE = {
    "schema_version": 1,
    "input_manifest_schema_version": GENERATION_SCHEMA_VERSION,
    "required_input_fields": sorted(V4_MANIFEST_FIELDS | {"manifest_sha256"}),
    "required_restore_receipt_fields": [
        "remote_commit", "fetched_at", "backup_manifest_sha256",
        "generation_manifest_sha256", "engine_database_sha256",
        "research_database_sha256", "semantic_health_sha256", "rpo_hours",
    ],
    "partition_contract": {
        "fingerprint": "ordered paths, lengths, and sha256 for every complete partition",
        "diff": "only changed fingerprints may emit add/delete segments",
        "restore": "all tables retain a final full logical checksum",
    },
    "rpo": {"config_key": "rpo_hours", "default": 24, "minimum": 1},
    "restore_drill": [
        "run only after a successful Sunday backup or its existing retry",
        "shallow-fetch the exact published commit into an empty directory",
        "verify the complete bundle tree before opening a database",
        "restore engine and research databases sequentially",
        "run read-only engine semantic health checks",
        "write one bounded receipt and remove every temporary database",
    ],
    "scheduler": "existing Sunday backup and retry only; no new timer",
}
REMOTE_RESTORE_PLAN = "restore-plan.json"


class BackupError(RuntimeError):
    """The backup could not be created or did not verify."""


class SourceFileMissing(BackupError):
    """An optional source artifact did not exist during the locked snapshot."""


def _safe_remote_relative(value: object, label: str) -> Path:
    if not isinstance(value, str) or not value:
        raise BackupError(f"remote restore {label} is invalid")
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != value:
        raise BackupError(f"remote restore {label} is invalid")
    return path


def _research_database_health(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise BackupError("remote research database is missing")
    connection = duckdb.connect(str(path), read_only=True)
    try:
        database = connection.execute("SELECT current_database()").fetchone()[0]
        catalog = _catalog_rows(connection, database)
        counts = _table_row_counts(
            connection, database,
            {(schema, table) for schema, table, _sql in catalog["tables"]},
        )
        return {
            "catalog_sha256": canonical_sha256(catalog),
            "row_counts_sha256": canonical_sha256(counts),
            "table_count": len(catalog["tables"]),
        }
    except duckdb.Error as exc:
        raise BackupError(f"remote research database is unreadable: {exc}") from exc
    finally:
        connection.close()


def write_remote_restore_plan(
    repository: Path,
    engine_bundle: Path,
    research_databases: list[Path],
) -> dict:
    """Publish the versioned handoff consumed by :func:`remote_restore_drill`."""
    repository = repository.resolve(strict=True)

    def relative(path: Path, label: str) -> str:
        try:
            return path.resolve(strict=True).relative_to(repository).as_posix()
        except (OSError, ValueError) as exc:
            raise BackupError(f"remote restore {label} must be inside its repository") from exc

    bundle_relative = relative(engine_bundle, "engine bundle")
    verify_backup(engine_bundle)
    research = []
    for database in research_databases:
        path = database.resolve(strict=True)
        _research_database_health(path)
        research.append({
            "path": relative(path, "research database"),
            "size_bytes": path.stat().st_size,
            "sha256": _sha256(path),
        })
    plan = {
        "schema_version": REMOTE_RESTORE_INTERFACE["schema_version"],
        "engine_bundle": bundle_relative,
        "research_databases": research,
    }
    write_text_atomic(
        repository / REMOTE_RESTORE_PLAN,
        json.dumps(plan, indent=2, sort_keys=True) + "\n",
    )
    return plan


def remote_restore_drill(
    remote: str,
    commit: str,
    receipt_path: Path,
    *,
    scratch_parent: Path,
    rpo_hours: float = 24,
    allow_unrecorded_duckdb_version: bool = False,
) -> dict:
    """Fetch one exact remote commit, verify/health-check it, and clean scratch."""
    if not isinstance(commit, str) or GIT_SHA_PATTERN.fullmatch(commit) is None:
        raise BackupError("remote restore commit is invalid")
    if not isinstance(rpo_hours, (int, float)) or not 1 <= rpo_hours <= 24 * 31:
        raise BackupError("remote restore RPO must be from 1 hour through 31 days")
    receipt_path = receipt_path.absolute()
    if os.path.lexists(receipt_path):
        raise BackupError("remote restore receipt already exists")
    scratch_parent.mkdir(parents=True, exist_ok=True)
    scratch_parent = scratch_parent.resolve(strict=True)
    key = "remote-restore-" + hashlib.sha256(os.fsencode(receipt_path)).hexdigest()
    with _open_destination_parent(scratch_parent) as parent_fd:
        _reap_abandoned_bundles(parent_fd, key)
        if shutil.disk_usage(scratch_parent).free < MIN_FREE_BYTES:
            raise BackupError("remote restore requires the 70-GiB reserve")
        name, checkout_fd = _make_temporary_bundle(parent_fd, key)
        try:
            receipt = _verify_remote_checkout(
                remote, commit, scratch_parent / name, checkout_fd, rpo_hours,
                allow_unrecorded_duckdb_version,
            )
        finally:
            try:
                _remove_temporary_bundle(parent_fd, name, checkout_fd)
            finally:
                os.close(checkout_fd)
    _publish_restore_receipt(receipt_path, receipt)
    return receipt


def _publish_restore_receipt(path: Path, receipt: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as staged:
        staged.write(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        staged.flush()
        os.fchmod(staged.fileno(), 0o644)
        try:
            os.link(staged.name, path)
        except FileExistsError as exc:
            raise BackupError("remote restore receipt already exists") from exc


def _verify_remote_checkout(
    remote: str, commit: str, checkout: Path, checkout_fd: int, rpo_hours: float,
    allow_unrecorded_duckdb_version: bool,
) -> dict:
    # An in-flight Git child keeps the directory lock even if the drill is killed.
    options = dict(cwd=_descriptor_path(checkout_fd), pass_fds=(checkout_fd,),
                   check=True, capture_output=True, text=True)
    try:
        commands = (
            ("git", "init", "-q"),
            ("git", "remote", "add", "origin", remote),
            ("git", "fetch", "-q", "--depth=1", "origin", commit),
            ("git", "checkout", "-q", "--detach", "FETCH_HEAD"),
        )
        for command in commands:
            subprocess.run(command, **options)
        fetched = subprocess.run(("git", "rev-parse", "HEAD"), **options).stdout.strip()
        if fetched != commit:
            raise BackupError("remote restore fetched a different commit")
        plan_path = checkout / REMOTE_RESTORE_PLAN
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BackupError("remote restore plan is unreadable") from exc
        if not isinstance(plan, dict) or set(plan) != {
            "schema_version", "engine_bundle", "research_databases",
        } or plan["schema_version"] != REMOTE_RESTORE_INTERFACE["schema_version"]:
            raise BackupError("remote restore plan is invalid")
        engine_bundle = checkout / _safe_remote_relative(
            plan["engine_bundle"], "engine bundle path",
        )
        for path in [engine_bundle, *engine_bundle.rglob("*")]:
            if path.is_symlink():
                raise BackupError("remote engine bundle must not contain symlinks")
            path.chmod(0o700 if path.is_dir() else 0o600)
        engine = verify_backup(
            engine_bundle, allow_unrecorded_duckdb_version=allow_unrecorded_duckdb_version,
        )
        research_results = []
        if not isinstance(plan["research_databases"], list):
            raise BackupError("remote restore research databases are invalid")
        for record in plan["research_databases"]:
            if not isinstance(record, dict) or set(record) != {"path", "size_bytes", "sha256"}:
                raise BackupError("remote restore research database record is invalid")
            relative = _safe_remote_relative(record["path"], "research database path")
            database = checkout / relative
            if (
                type(record["size_bytes"]) is not int
                or record["size_bytes"] < 0
                or not _valid_hash(record["sha256"], SHA256_PATTERN)
                or database.stat().st_size != record["size_bytes"]
                or _sha256(database) != record["sha256"]
            ):
                raise BackupError("remote research database identity does not match")
            research_results.append({"path": relative.as_posix(), **_research_database_health(database)})
        health = {
            "engine_database_snapshot_sha256": engine["database_snapshot_sha256"],
            "research": research_results,
        }
        manifest, backup_manifest_sha256 = _load_manifest(engine_bundle)
        created_at = datetime.fromisoformat(manifest["created_at"])
        if created_at < datetime.now(timezone.utc) - timedelta(hours=rpo_hours):
            raise BackupError("remote engine backup exceeds the configured RPO")
        generation = manifest.get("generation")
        if not isinstance(generation, dict):
            raise BackupError("remote engine bundle is not generation-backed")
        return {
            "remote_commit": fetched,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "backup_manifest_sha256": backup_manifest_sha256,
            "generation_manifest_sha256": generation["manifest_sha256"],
            "engine_database_sha256": engine["database_sha256"],
            "research_database_sha256": canonical_sha256(research_results),
            "semantic_health_sha256": canonical_sha256(health),
            "rpo_hours": rpo_hours,
        }
    except subprocess.CalledProcessError as exc:
        raise BackupError("remote restore fetch failed") from exc


@contextmanager
def _relative_directory_fd(root: Path, parts: tuple[str, ...], *, create: bool):
    """Open a directory chain without following any component symlink."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    directory = getattr(os, "O_DIRECTORY", None)
    if nofollow is None or directory is None:
        raise BackupError("secure descriptor-relative path traversal is unavailable")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | directory
        | nofollow
    )
    with ExitStack() as stack:
        try:
            current = os.open(root, flags)
        except OSError as exc:
            raise BackupError("repository root must be a directory") from exc
        stack.callback(os.close, current)
        for part in parts:
            if part in {"", ".", ".."}:
                raise BackupError("relative path contains an unsafe directory component")
            if create:
                try:
                    os.mkdir(part, mode=0o755, dir_fd=current)
                except FileExistsError:
                    pass
                except OSError as exc:
                    raise BackupError("could not create relative directory") from exc
            try:
                child = os.open(part, flags, dir_fd=current)
            except OSError as exc:
                raise BackupError("relative path parent must be a non-symlinked directory") from exc
            stack.callback(os.close, child)
            current = child
        yield current


def _open_lock_file(repo_root: Path, relative: str):
    parts = Path(relative).parts
    if not parts or Path(relative).is_absolute():
        raise BackupError(f"lock path is invalid: {relative}")
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise BackupError("secure no-follow lock opening is unavailable")
    flags = (
        os.O_APPEND
        | os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_CLOEXEC", 0)
        | nofollow
        | getattr(os, "O_NONBLOCK", 0)
    )
    with _relative_directory_fd(repo_root, parts[:-1], create=True) as parent:
        try:
            descriptor = os.open(parts[-1], flags, 0o644, dir_fd=parent)
        except OSError as exc:
            raise BackupError(f"lock path must be a regular file: {relative}") from exc
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise BackupError(f"lock path must be a regular file: {relative}")
        except Exception:
            os.close(descriptor)
            raise
        return os.fdopen(descriptor, "a")


@contextmanager
def _exclusive_backup_window(
    repo_root: Path, *, skip_locks: frozenset[str] = frozenset(),
):
    """Prevent overlapping backups and cooperating scheduled writers."""
    if not skip_locks.issubset(LOCK_FILES):
        raise BackupError("unknown inherited producer lock")
    with ExitStack() as stack:
        for relative in LOCK_FILES:
            if relative in skip_locks:
                continue
            handle = stack.enter_context(_open_lock_file(repo_root, relative))
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise BackupError(f"active process holds {relative}; backup not started") from exc
            stack.callback(fcntl.flock, handle.fileno(), fcntl.LOCK_UN)
        yield


def _sql_string(value: str) -> str:
    if "\x00" in value:
        raise BackupError("database path contains a NUL byte")
    return "'" + value.replace("'", "''") + "'"


def _identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _stat_identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _inode_identity(value: os.stat_result) -> tuple[int, int]:
    return value.st_dev, value.st_ino


def _read_bounded_descriptor(descriptor: int, *, max_bytes: int) -> bytes:
    chunks = []
    remaining = max_bytes + 1
    while remaining:
        chunk = os.read(descriptor, min(remaining, 64 * 1024))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_source_file(
    repo_root: Path, relative: str, label: str, *, data_dir: Path | None = None,
) -> bytes:
    max_bytes = (
        MAX_META_SNAPSHOT_BYTES if relative == "data/_meta.json"
        else MAX_OPERATIONAL_FILE_BYTES
    )
    parts = Path(relative).parts
    if not parts or Path(relative).is_absolute():
        raise BackupError(f"required {label} path is invalid: {relative}")
    source_root = repo_root
    source_parts = parts
    if (
        data_dir is not None and data_dir != repo_root / "data"
        and parts[0] == "data"
    ):
        source_root = data_dir
        source_parts = parts[1:]
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise BackupError("secure no-follow evidence opening is unavailable")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | nofollow
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        with _relative_directory_fd(source_root, source_parts[:-1], create=False) as parent:
            descriptor = os.open(source_parts[-1], flags, dir_fd=parent)
            try:
                before = os.fstat(descriptor)
                if not stat.S_ISREG(before.st_mode):
                    raise BackupError(f"required {label} is not a regular file: {relative}")
                content = _read_bounded_descriptor(descriptor, max_bytes=max_bytes)
                after = os.fstat(descriptor)
                path_after = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            finally:
                os.close(descriptor)
    except BackupError:
        raise
    except FileNotFoundError as exc:
        raise SourceFileMissing(f"required {label} missing: {relative}") from exc
    except OSError as exc:
        raise BackupError(f"required {label} missing: {relative}") from exc
    if len(content) > max_bytes:
        raise BackupError(
            f"required {label} exceeds {max_bytes} bytes: {relative}"
        )
    if (
        _stat_identity(before) != _stat_identity(after)
        or _stat_identity(after) != _stat_identity(path_after)
        or not stat.S_ISREG(path_after.st_mode)
        or len(content) != before.st_size
    ):
        raise BackupError(f"{label} changed during backup: {relative}")
    return content


def _require_private(path: Path, *, directory: bool, label: str) -> None:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        expected_type = path.is_dir() if directory else path.is_file()
    except OSError as exc:
        raise BackupError(f"{label} is missing or unreadable") from exc
    if not expected_type or mode & 0o077:
        kind = "directory" if directory else "regular file"
        raise BackupError(f"{label} must be an owner-only {kind}")


def _mkdir_private_tree(root: Path, directory: Path) -> None:
    """Create a bundle-relative directory chain with explicit private modes."""
    try:
        relative = directory.relative_to(root)
    except ValueError as exc:
        raise BackupError("backup directory path escapes bundle") from exc
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise BackupError("backup directory tree must not use symlinks")
        try:
            current.mkdir(mode=0o700, exist_ok=True)
            current.chmod(0o700)
        except OSError as exc:
            raise BackupError(f"could not create private backup directory: {current}") from exc
        _require_private(current, directory=True, label="backup directory")


def _publish_no_replace(parent_fd: int, source_name: str, destination_name: str) -> None:
    """Atomically rename two leaf names within one already-open directory."""
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        renameat2 = libc.renameat2
    except AttributeError as exc:
        raise BackupError("atomic no-replace publication is unavailable") from exc
    renameat2.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    result = renameat2(
        parent_fd,
        os.fsencode(source_name),
        parent_fd,
        os.fsencode(destination_name),
        RENAME_NOREPLACE,
    )
    if result == 0:
        return
    error_number = ctypes.get_errno()
    if error_number in {errno.EEXIST, errno.ENOTEMPTY}:
        raise BackupError("backup destination already exists; refusing to overwrite")
    raise BackupError(
        f"could not atomically publish backup without overwrite: {os.strerror(error_number)}"
    )


@contextmanager
def _open_destination_parent(parent: Path):
    """Anchor a canonical destination parent without following a replacement symlink."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    directory = getattr(os, "O_DIRECTORY", None)
    if nofollow is None or directory is None:
        raise BackupError("secure destination parent opening is unavailable")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | directory | nofollow
    try:
        descriptor = os.open(parent, flags)
    except OSError as exc:
        raise BackupError("backup destination parent is unavailable") from exc
    try:
        _require_destination_parent_identity(parent, descriptor, published=False)
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _open_source_database(source: Path):
    """Retain a descriptor reached through a no-follow canonical parent chain."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise BackupError("secure source database opening is unavailable")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | nofollow
    anchor = Path(source.anchor)
    parts = source.relative_to(anchor).parts
    if not parts:
        raise BackupError("source database is missing or is not a regular file")
    with _relative_directory_fd(anchor, parts[:-1], create=False) as parent_fd:
        try:
            descriptor = os.open(parts[-1], flags, dir_fd=parent_fd)
        except OSError as exc:
            raise BackupError("source database is missing or is not a regular file") from exc
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                raise BackupError("source database is missing or is not a regular file")
            yield parent_fd, descriptor, opened
        finally:
            os.close(descriptor)


@contextmanager
def _open_bundle_for_verification(bundle: Path):
    """Retain a bundle reached through a no-follow absolute parent chain."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    directory = getattr(os, "O_DIRECTORY", None)
    if nofollow is None or directory is None:
        raise BackupError("secure backup bundle opening is unavailable")
    requested = bundle.absolute()
    anchor = Path(requested.anchor)
    parts = requested.relative_to(anchor).parts
    if not parts:
        raise BackupError("backup bundle must be a directory, not a symlink")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | directory | nofollow
    with _relative_directory_fd(anchor, parts[:-1], create=False) as parent_fd:
        try:
            descriptor = os.open(parts[-1], flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                raise BackupError("backup bundle is missing or unreadable") from exc
            raise BackupError("backup bundle must be a directory, not a symlink") from exc
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISDIR(opened.st_mode):
                raise BackupError("backup bundle must be a directory, not a symlink")
            yield requested, parent_fd, descriptor, opened
        finally:
            os.close(descriptor)


def _require_destination_parent_identity(
    parent: Path, parent_fd: int, *, published: bool
) -> None:
    """Require the visible destination parent to remain the opened directory."""
    try:
        opened = os.fstat(parent_fd)
        visible = os.stat(parent, follow_symlinks=False)
    except OSError as exc:
        phase = "after publication" if published else "during backup"
        raise BackupError(f"backup destination parent changed {phase}") from exc
    if (
        not stat.S_ISDIR(opened.st_mode)
        or not stat.S_ISDIR(visible.st_mode)
        or _inode_identity(opened) != _inode_identity(visible)
    ):
        phase = "after publication" if published else "during backup"
        raise BackupError(f"backup destination parent changed {phase}")


def _wal_identity(source_parent_fd: int, source_name: str) -> tuple | None:
    """The stat identity of the source's WAL beside it, or None when it has none."""
    try:
        info = os.stat(f"{source_name}.wal", dir_fd=source_parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BackupError("source database WAL is unreadable") from exc
    if not stat.S_ISREG(info.st_mode):
        raise BackupError("source database WAL is not a regular file")
    return _stat_identity(info)


def _require_source_database_identity(
    source: Path, source_parent_fd: int, source_fd: int, initial: os.stat_result,
    initial_wal: tuple | None = None,
) -> None:
    """Require the no-follow source chain, opened database and WAL to remain unchanged."""
    anchor = Path(source.anchor)
    parts = source.relative_to(anchor).parts
    try:
        opened = os.fstat(source_fd)
        anchored = os.stat(parts[-1], dir_fd=source_parent_fd, follow_symlinks=False)
        with _relative_directory_fd(anchor, parts[:-1], create=False) as visible_parent_fd:
            visible_parent = os.fstat(visible_parent_fd)
            visible = os.stat(parts[-1], dir_fd=visible_parent_fd, follow_symlinks=False)
    except OSError as exc:
        raise BackupError("source database changed during backup") from exc
    except BackupError as exc:
        raise BackupError("source database changed during backup") from exc
    if (
        _inode_identity(os.fstat(source_parent_fd)) != _inode_identity(visible_parent)
        or not stat.S_ISREG(opened.st_mode)
        or not stat.S_ISREG(anchored.st_mode)
        or not stat.S_ISREG(visible.st_mode)
        or _stat_identity(initial) != _stat_identity(opened)
        or _stat_identity(opened) != _stat_identity(anchored)
        or _stat_identity(anchored) != _stat_identity(visible)
    ):
        raise BackupError("source database changed during backup")
    # A writer outside the producer locks commits to the WAL first: its identity must hold.
    if _wal_identity(source_parent_fd, parts[-1]) != initial_wal:
        raise BackupError("source database WAL changed during backup")


def _require_verified_bundle_identity(
    bundle: Path, parent_fd: int, bundle_fd: int, initial: os.stat_result
) -> None:
    """Require the opened bundle and its visible no-follow path to remain unchanged."""
    anchor = Path(bundle.anchor)
    parts = bundle.relative_to(anchor).parts
    try:
        opened = os.fstat(bundle_fd)
        anchored = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
        with _relative_directory_fd(anchor, parts[:-1], create=False) as visible_parent_fd:
            visible_parent = os.fstat(visible_parent_fd)
            visible = os.stat(parts[-1], dir_fd=visible_parent_fd, follow_symlinks=False)
    except (OSError, BackupError) as exc:
        raise BackupError("backup bundle changed during verification") from exc
    if (
        _inode_identity(os.fstat(parent_fd)) != _inode_identity(visible_parent)
        or not stat.S_ISDIR(opened.st_mode)
        or not stat.S_ISDIR(anchored.st_mode)
        or not stat.S_ISDIR(visible.st_mode)
        or _stat_identity(initial) != _stat_identity(opened)
        or _stat_identity(opened) != _stat_identity(anchored)
        or _stat_identity(anchored) != _stat_identity(visible)
    ):
        raise BackupError("backup bundle changed during verification")


def _descriptor_path(descriptor: int) -> Path:
    """Return a pathname that remains bound to an already-open Linux object."""
    path = Path("/proc/self/fd") / str(descriptor)
    try:
        if _inode_identity(path.stat()) != _inode_identity(os.fstat(descriptor)):
            raise BackupError("directory descriptor path has changed")
    except OSError as exc:
        raise BackupError("directory descriptor path is unavailable") from exc
    return path


def _bundle_tree_identity(bundle: Path) -> dict[str, tuple[int, int, int, int, int, int]]:
    """Capture inode, type, size, and timestamp identity for a complete bundle tree."""
    try:
        paths = [bundle, *bundle.rglob("*")]
        result = {}
        for path in paths:
            relative = "." if path == bundle else path.relative_to(bundle).as_posix()
            # The root is a trusted open descriptor path, not a bundle member.
            # Its procfs symlink metadata is unrelated to the held directory.
            value = path.stat() if path == bundle else path.lstat()
            result[relative] = (
                value.st_dev,
                value.st_ino,
                value.st_mode,
                value.st_size,
                value.st_mtime_ns,
                value.st_ctime_ns,
            )
    except OSError as exc:
        raise BackupError("backup bundle changed during verification") from exc
    return result


def _staging_identity(parent_fd: int, name: str, fd: int) -> bytes:
    parent, stage = os.fstat(parent_fd), os.fstat(fd)
    return os.fsencode(f"{parent.st_dev}:{parent.st_ino}:{stage.st_dev}:{stage.st_ino}:{name}")


def _reap_abandoned_bundles(parent_fd: int, destination_name: str) -> None:
    """Only an unlocked, private staging inode tagged for this exact entry can be reclaimed."""
    prefix = f".{destination_name}."
    for name in os.listdir(parent_fd):
        if not name.startswith(prefix) or not re.fullmatch("[0-9a-f]{16}", name[len(prefix):]):
            continue
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY,
                                 dir_fd=parent_fd)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            continue
        try:
            try:
                tag = os.getxattr(descriptor, _STAGING_ATTR)
            except OSError as exc:
                if exc.errno in _NO_STAGING_ATTR:
                    continue
                raise
            if tag != _staging_identity(parent_fd, name, descriptor):
                continue
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            info = os.fstat(descriptor)
            if info.st_uid == os.geteuid() and not info.st_mode & 0o077:
                _remove_temporary_bundle(parent_fd, name, descriptor)
        finally:
            os.close(descriptor)


def _make_temporary_bundle(parent_fd: int, destination_name: str) -> tuple[str, int]:
    """Create an owner-private temporary bundle relative to the anchored parent."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    directory = getattr(os, "O_DIRECTORY", None)
    if nofollow is None or directory is None:
        raise BackupError("secure temporary bundle opening is unavailable")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | directory | nofollow
    for _attempt in range(100):
        name = f".{destination_name}.{secrets.token_hex(8)}"
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            continue
        except OSError as exc:
            raise BackupError("could not create temporary backup bundle") from exc
        try:
            descriptor = os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            try:
                os.rmdir(name, dir_fd=parent_fd)
            except OSError:
                pass
            raise BackupError("could not open temporary backup bundle") from exc
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                os.setxattr(descriptor, _STAGING_ATTR,
                            _staging_identity(parent_fd, name, descriptor))
            except OSError as exc:
                if exc.errno not in _NO_STAGING_ATTR:
                    raise
                logging.getLogger(__name__).warning(
                    "Backup destination cannot tag scratch; a killed backup needs manual cleanup"
                )
        except BaseException:
            try:
                _remove_temporary_bundle(parent_fd, name, descriptor)
            finally:
                os.close(descriptor)
            raise
        return name, descriptor
    raise BackupError("could not allocate a unique temporary backup bundle")


def _temporary_bundle_matches(parent_fd: int, name: str, bundle_fd: int) -> bool:
    """Return whether a parent entry still names the opened temporary directory."""
    try:
        visible = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        opened = os.fstat(bundle_fd)
    except OSError:
        return False
    return (
        stat.S_ISDIR(visible.st_mode)
        and stat.S_ISDIR(opened.st_mode)
        and _inode_identity(visible) == _inode_identity(opened)
    )


def _require_temporary_bundle_identity(parent_fd: int, name: str, bundle_fd: int) -> None:
    if not _temporary_bundle_matches(parent_fd, name, bundle_fd):
        raise BackupError("temporary backup bundle changed during creation")


def _remove_temporary_bundle(parent_fd: int, name: str, bundle_fd: int) -> None:
    """Remove only the unchanged unpublished bundle entry through its parent."""
    if not _temporary_bundle_matches(parent_fd, name, bundle_fd):
        return
    # Delete through the held descriptor: a renamed entry must never redirect recursion.
    for child in os.listdir(bundle_fd):
        if stat.S_ISDIR(os.stat(child, dir_fd=bundle_fd, follow_symlinks=False).st_mode):
            shutil.rmtree(child, dir_fd=bundle_fd)
        else:
            os.unlink(child, dir_fd=bundle_fd)
    if _temporary_bundle_matches(parent_fd, name, bundle_fd):
        os.rmdir(name, dir_fd=parent_fd)


def _sync_directory_fd(descriptor: int, *, label: str) -> None:
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISDIR(opened.st_mode):
            raise BackupError(f"{label} has an unexpected file type")
        os.fsync(descriptor)
    except BackupError:
        raise
    except OSError as exc:
        raise BackupError(f"could not durably synchronize {label}: {exc}") from exc


def _fsync_path(path: Path, *, directory: bool, label: str) -> None:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    directory_flag = getattr(os, "O_DIRECTORY", None)
    if nofollow is None or (directory and directory_flag is None):
        raise BackupError("durable no-follow backup synchronization is unavailable")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | nofollow
    if directory:
        flags |= directory_flag
    try:
        descriptor = os.open(path, flags)
        try:
            opened = os.fstat(descriptor)
            expected = stat.S_ISDIR(opened.st_mode) if directory else stat.S_ISREG(opened.st_mode)
            if not expected:
                raise BackupError(f"{label} has an unexpected file type")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except BackupError:
        raise
    except OSError as exc:
        raise BackupError(f"could not durably synchronize {label}: {exc}") from exc


def _sync_bundle(bundle: Path, bundle_fd: int | None = None) -> None:
    """Persist verified bundle content and directory entries before publication."""
    try:
        paths = list(bundle.rglob("*"))
    except OSError as exc:
        raise BackupError(f"backup tree is unreadable during synchronization: {exc}") from exc
    for path in (candidate for candidate in paths if not candidate.is_dir()):
        _fsync_path(path, directory=False, label="backup file")
    directories = [candidate for candidate in paths if candidate.is_dir()]
    for path in sorted(directories, key=lambda candidate: len(candidate.parts), reverse=True):
        _fsync_path(path, directory=True, label="backup directory")
    if bundle_fd is None:
        _fsync_path(bundle, directory=True, label="backup bundle")
    else:
        _sync_directory_fd(bundle_fd, label="backup bundle")


def _valid_hash(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _valid_optional_hash(value: object, pattern: re.Pattern[str], eligible: bool) -> bool:
    return _valid_hash(value, pattern) or (value is None and not eligible)


def _is_nonnegative_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _validate_nonnegative_int(value: object, label: str) -> None:
    if not _is_nonnegative_int(value):
        raise BackupError(f"{label} must be a non-negative integer")


def _validate_created_at(created_at: object) -> None:
    try:
        parsed_at = datetime.fromisoformat(created_at)
    except (TypeError, ValueError) as exc:
        raise BackupError("backup creation timestamp is invalid") from exc
    if parsed_at.tzinfo is None or parsed_at.utcoffset() != timezone.utc.utcoffset(parsed_at):
        raise BackupError("backup creation timestamp must be UTC")
    if parsed_at.isoformat() != created_at:
        raise BackupError("backup creation timestamp is not canonical")


def _validate_source_database(source: object) -> None:
    if not isinstance(source, dict) or set(source) != {"kind", "path"}:
        raise BackupError("source database location is invalid")
    kind = source["kind"]
    path = source["path"]
    if kind == "external":
        if path is not None:
            raise BackupError("external source database path must be omitted")
    elif kind == "repository-relative":
        if not isinstance(path, str) or not path:
            raise BackupError("repository source database path is invalid")
        relative = Path(path)
        if (
            relative.is_absolute()
            or not relative.parts
            or ".." in relative.parts
            or relative.as_posix() != path
        ):
            raise BackupError("repository source database path is invalid")
    else:
        raise BackupError("source database location kind is invalid")


def _validate_research_identity(research: object, eligible: bool) -> None:
    if not isinstance(research, dict) or set(research) != {"sha256", "file_count"}:
        raise BackupError("release research identity is invalid")
    if not _valid_optional_hash(research["sha256"], SHA256_PATTERN, eligible):
        raise BackupError("release research hash is invalid")
    file_count = research["file_count"]
    if isinstance(file_count, bool) or not isinstance(file_count, int) or file_count <= 0:
        raise BackupError("release research file count is invalid")


def _validate_release_identity(release: object) -> None:
    if not isinstance(release, dict) or set(release) != RELEASE_IDENTITY_FIELDS:
        raise BackupError("release identity is invalid")
    eligible = release["release_eligible"]
    status = release["status"]
    if not isinstance(eligible, bool) or status not in {"release-candidate", "non-releasable"}:
        raise BackupError("release identity status is invalid")
    if eligible != (status == "release-candidate"):
        raise BackupError("release identity eligibility is inconsistent")
    if not _valid_hash(release["manifest_sha256"], SHA256_PATTERN):
        raise BackupError("release identity manifest_sha256 is invalid")
    if not _valid_optional_hash(release["working_tree_sha256"], SHA256_PATTERN, eligible):
        raise BackupError("release identity working_tree_sha256 is invalid")
    if not _valid_optional_hash(release["git_sha"], GIT_SHA_PATTERN, eligible):
        raise BackupError("release identity git_sha is invalid")
    _validate_research_identity(release["research_runtime"], eligible)


def _validate_count_map(value: object, label: str) -> None:
    if not isinstance(value, dict) or any(
        not isinstance(key, str) or not key or not _is_nonnegative_int(count)
        for key, count in value.items()
    ):
        raise BackupError(f"backup database snapshot {label} is invalid")


def _validate_snapshot_fields(snapshot: object, schema_version: int) -> dict:
    if not isinstance(snapshot, dict):
        raise BackupError("backup database snapshot has unexpected or missing fields")
    accepted_fields = {frozenset(SNAPSHOT_FIELDS)}
    if schema_version <= 3:
        accepted_fields.add(frozenset(PRE_GENERATION_SNAPSHOT_FIELDS))
    if schema_version == 1:
        accepted_fields.add(frozenset(LEGACY_SNAPSHOT_FIELDS))
    if frozenset(snapshot) not in accepted_fields:
        raise BackupError("backup database snapshot has unexpected or missing fields")
    return snapshot


def _validate_snapshot(snapshot: object, *, schema_version: int) -> None:
    snapshot = _validate_snapshot_fields(snapshot, schema_version)
    if not _valid_hash(snapshot["schema_sha256"], SHA256_PATTERN):
        raise BackupError("backup database snapshot schema hash is invalid")
    if not _valid_hash(snapshot["active_portfolios_sha256"], SHA256_PATTERN):
        raise BackupError("backup database snapshot active-portfolios hash is invalid")
    for field in ("table_count", "view_count", "active_portfolio_count"):
        _validate_nonnegative_int(snapshot[field], f"backup database snapshot {field}")
    if "index_count" in snapshot:
        _validate_nonnegative_int(
            snapshot["index_count"], "backup database snapshot index_count"
        )
    _validate_count_map(snapshot["row_counts"], "row_counts")
    _validate_count_map(snapshot["job_states"], "job_states")
    if "table_sha256" in snapshot:
        table_hashes = snapshot["table_sha256"]
        if (
            not isinstance(table_hashes, dict)
            or set(table_hashes) != set(snapshot["row_counts"])
            or any(not _valid_hash(value, SHA256_PATTERN) for value in table_hashes.values())
        ):
            raise BackupError("backup database snapshot table hashes are invalid")
    if "sequence_state" in snapshot:
        states = snapshot["sequence_state"]
        fields = {
            "schema", "name", "min_value", "max_value", "increment_by", "cycle",
            "next_value",
        }
        if not isinstance(states, list) or any(
            not isinstance(state, dict)
            or set(state) != fields
            or not isinstance(state["schema"], str)
            or not isinstance(state["name"], str)
            or any(
                isinstance(state[name], bool) or not isinstance(state[name], int)
                for name in ("min_value", "max_value", "increment_by", "next_value")
            )
            or not isinstance(state["cycle"], bool)
            for state in states
        ):
            raise BackupError("backup database snapshot sequence state is invalid")
    latest_price_date = snapshot["latest_price_date"]
    if latest_price_date is not None:
        try:
            parsed_date = date.fromisoformat(latest_price_date)
        except (TypeError, ValueError) as exc:
            raise BackupError("backup database snapshot latest price date is invalid") from exc
        if parsed_date.isoformat() != latest_price_date:
            raise BackupError("backup database snapshot latest price date is invalid")


def _validate_database_metadata(database: object, *, schema_version: int) -> None:
    if (
        not isinstance(database, dict)
        or set(database) - {"duckdb_version"} != DATABASE_FIELDS
        or not isinstance(database.get("duckdb_version", ""), str)
    ):
        raise BackupError("backup database manifest is invalid")
    if database["filename"] != DATABASE_FILENAME:
        raise BackupError("backup database filename is invalid")
    _validate_nonnegative_int(database["size_bytes"], "backup database size_bytes")
    if not _valid_hash(database["sha256"], SHA256_PATTERN):
        raise BackupError("backup database hash is invalid")
    _validate_snapshot(database["snapshot"], schema_version=schema_version)


def _validate_evidence_metadata(evidence: object) -> None:
    _validate_file_records(evidence, EVIDENCE_FILES, "prospective evidence")


def _operational_files(latest_price_date: object) -> tuple[str, ...]:
    if not isinstance(latest_price_date, str):
        raise BackupError("operational artifacts require a latest price date")
    return (*OPERATIONAL_STATIC_FILES, *(
        f"data/screens/{latest_price_date}.{suffix}" for suffix in ("md", "csv")
    ))


def _validate_file_records(files: object, expected: tuple[str, ...], label: str) -> None:
    if not isinstance(files, dict) or set(files) != set(expected):
        raise BackupError(f"{label} manifest has unexpected or missing entries")
    for relative, record in files.items():
        if not isinstance(record, dict) or set(record) != EVIDENCE_RECORD_FIELDS:
            raise BackupError(f"{label} manifest is invalid: {relative}")
        expected_path = (Path("evidence") / relative).as_posix()
        if not isinstance(record["bundle_path"], str) or record["bundle_path"] != expected_path:
            raise BackupError(f"{label} path is invalid: {relative}")
        _validate_nonnegative_int(record["size_bytes"], f"{label} size_bytes: {relative}")
        if not _valid_hash(record["sha256"], SHA256_PATTERN):
            raise BackupError(f"{label} hash is invalid: {relative}")


def _validate_operational_metadata(artifacts: object, snapshot: dict) -> None:
    _validate_file_records(
        artifacts,
        _operational_files(snapshot["latest_price_date"]),
        "operational artifacts",
    )


def _validate_operational_controls(controls: object) -> None:
    if not isinstance(controls, dict) or not set(controls).issubset(
        OPTIONAL_OPERATIONAL_CONTROL_FILES
    ):
        raise BackupError(
            "operational controls manifest has unexpected or missing entries"
        )
    _validate_file_records(
        controls,
        tuple(relative for relative in OPTIONAL_OPERATIONAL_CONTROL_FILES if relative in controls),
        "operational controls",
    )


def _validate_generation_metadata(generation: object) -> None:
    if not isinstance(generation, dict) or set(generation) != GENERATION_FIELDS:
        raise BackupError("backup generation identity is invalid")
    if (
        not isinstance(generation["generation_id"], str)
        or not generation["generation_id"].startswith("market-")
        or not _valid_hash(generation["manifest_sha256"], SHA256_PATTERN)
        or not _valid_hash(generation["catalog_sha256"], SHA256_PATTERN)
        or not _is_nonnegative_int(generation["database_schema_id"])
    ):
        raise BackupError("backup generation identity is invalid")
    _validate_created_at(generation["as_of"])


def _validate_manifest_metadata(manifest: dict, schema_version: int) -> None:
    expected_fields = {
        1: V1_MANIFEST_FIELDS,
        2: V2_MANIFEST_FIELDS,
        3: V3_MANIFEST_FIELDS,
        4: V4_MANIFEST_FIELDS,
    }[schema_version]
    if set(manifest) != expected_fields:
        raise BackupError("backup manifest has unexpected or missing fields")
    _validate_created_at(manifest["created_at"])
    _validate_source_database(manifest["source_database"])
    _validate_database_metadata(manifest["database"], schema_version=schema_version)
    _validate_evidence_metadata(manifest["prospective_evidence"])
    if schema_version >= 2:
        _validate_operational_metadata(
            manifest["operational_artifacts"], manifest["database"]["snapshot"]
        )
    if schema_version >= 3:
        _validate_operational_controls(manifest["operational_controls"])
    if schema_version >= 4:
        _validate_generation_metadata(manifest["generation"])
    _validate_release_identity(manifest["release_identity"])


def _catalog_rows(connection: duckdb.DuckDBPyConnection, database: str) -> dict:
    tables = connection.execute(
        "SELECT schema_name, table_name, sql FROM duckdb_tables() "
        "WHERE database_name = ? AND NOT internal AND NOT temporary "
        "ORDER BY schema_name, table_name",
        [database],
    ).fetchall()
    views = connection.execute(
        "SELECT schema_name, view_name, sql FROM duckdb_views() "
        "WHERE database_name = ? AND NOT internal AND NOT temporary "
        "ORDER BY schema_name, view_name",
        [database],
    ).fetchall()
    indexes = connection.execute(
        "SELECT schema_name, index_name, table_name, is_unique, is_primary, sql "
        "FROM duckdb_indexes() WHERE database_name = ? "
        "ORDER BY schema_name, index_name",
        [database],
    ).fetchall()
    return {"tables": tables, "views": views, "indexes": indexes}


def _table_row_counts(
    connection: duckdb.DuckDBPyConnection,
    database: str,
    table_names: set[tuple[str, str]],
) -> dict[str, int]:
    row_counts = {}
    for schema, table in sorted(table_names):
        qualified = ".".join(map(_identifier, (database, schema, table)))
        row_counts[f"{schema}.{table}"] = connection.execute(
            f"SELECT COUNT(*) FROM {qualified}"
        ).fetchone()[0]
    return row_counts


def database_snapshot(
    connection: duckdb.DuckDBPyConnection,
    database: str,
    *,
    include_content: bool = True,
) -> dict:
    """Return restore invariants for one attached database."""
    catalog = _catalog_rows(connection, database)
    table_names = {(schema, table) for schema, table, _sql in catalog["tables"]}
    missing = sorted(REQUIRED_TABLES - {table for _schema, table in table_names})
    if missing:
        raise BackupError(f"required database tables missing: {', '.join(missing)}")
    row_counts = _table_row_counts(connection, database, table_names)
    prefix = f"{_identifier(database)}.{_identifier('main')}"
    latest_price_date = connection.execute(
        f"SELECT CAST(MAX(date) AS VARCHAR) FROM {prefix}.{_identifier('prices')}"
    ).fetchone()[0]
    job_states = dict(
        connection.execute(
            f"SELECT state, COUNT(*) FROM {prefix}.{_identifier('jobs')} "
            "GROUP BY state ORDER BY state"
        ).fetchall()
    )
    active_portfolios = connection.execute(
        f"SELECT id, name, strategy, config, CAST(created AS VARCHAR), cash, initial_cash, "
        f"execution_profile FROM {prefix}.{_identifier('portfolios')} "
        "WHERE active ORDER BY id"
    ).fetchall()
    result = {
        "schema_sha256": canonical_sha256(catalog),
        "table_count": len(catalog["tables"]),
        "view_count": len(catalog["views"]),
        "index_count": len(catalog["indexes"]),
        "row_counts": row_counts,
        "latest_price_date": latest_price_date,
        "job_states": job_states,
        "active_portfolio_count": len(active_portfolios),
        "active_portfolios_sha256": canonical_sha256(active_portfolios),
        "sequence_state": sequence_state(connection, database),
    }
    if include_content:
        result["table_sha256"] = {
            f"{schema}.{table}": table_logical_sha256(
                connection, database, schema, table,
            )
            for schema, table in sorted(table_names)
        }
    return result


def _copy_database(source: Path, destination: Path) -> dict:
    connection = duckdb.connect()
    try:
        create = "" if destination.exists() else f" (STORAGE_VERSION '{DUCKDB_STORAGE_VERSION}')"
        connection.execute(f"ATTACH {_sql_string(str(destination))} AS backup_target{create}")
        connection.execute(f"ATTACH {_sql_string(str(source))} AS backup_source (READ_ONLY)")
        source_snapshot = database_snapshot(connection, "backup_source")
        connection.execute("COPY FROM DATABASE backup_source TO backup_target")
        target_snapshot = database_snapshot(connection, "backup_target")
        connection.execute("DETACH backup_target")
        connection.execute("DETACH backup_source")
    except duckdb.Error as exc:
        raise BackupError(f"DuckDB snapshot failed: {exc}") from exc
    finally:
        connection.close()
    if target_snapshot != source_snapshot:
        raise BackupError("copied database invariants do not match the source snapshot")
    return target_snapshot


@contextmanager
def _open_source_wal(source_parent_fd: int, source_name: str):
    """Yield a readable path to the source's WAL, or None when it has none."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(f"{source_name}.wal", flags, dir_fd=source_parent_fd)
    except FileNotFoundError:
        yield None
        return
    except OSError as exc:
        raise BackupError("source database WAL is not a regular file") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise BackupError("source database WAL is not a regular file")
        yield _descriptor_path(descriptor)
    finally:
        os.close(descriptor)


def _copy_database_file(source: Path, destination: Path, wal: Path | None = None) -> dict:
    """Copy a quiesced database's bytes and prove the copy logically equal to the source.

    The caller holds every producer lock, so no cooperating writer changes the file while
    it is read. A pending WAL is copied beside the file and replayed into the copy, which is
    then checkpointed into a single file. Unlike ``COPY FROM DATABASE`` (one uncommitted
    transaction that grows toward 80% of host memory), only the two logical snapshots use
    memory, and their fingerprints run under a fixed DuckDB cap.
    """
    def snapshot(path: Path, alias: str) -> dict:
        connection = duckdb.connect()
        try:
            connection.execute(f"ATTACH {_sql_string(str(path))} AS {alias} (READ_ONLY)")
            result = database_snapshot(connection, alias)
            connection.execute(f"DETACH {alias}")
            return result
        except duckdb.Error as exc:
            raise BackupError(f"DuckDB snapshot failed: {exc}") from exc
        finally:
            connection.close()

    source_snapshot = snapshot(source, "backup_source")
    try:
        shutil.copyfile(source, destination)
        if wal is not None:
            copied_wal = destination.with_name(f"{destination.name}.wal")
            shutil.copyfile(wal, copied_wal)
            replay = duckdb.connect(str(destination))
            try:
                replay.execute("CHECKPOINT")
            finally:
                replay.close()
            if os.path.lexists(copied_wal):
                raise BackupError("copied database WAL was not checkpointed")
    except (OSError, duckdb.Error) as exc:
        raise BackupError(f"database file copy failed: {exc}") from exc
    target_snapshot = snapshot(destination, "backup_target")
    if target_snapshot != source_snapshot:
        raise BackupError("copied database invariants do not match the source snapshot")
    return target_snapshot


def _copy_files(
    repo_root: Path, bundle: Path, relatives: tuple[str, ...], label: str,
    *, data_dir: Path | None = None,
) -> dict[str, dict]:
    result = {}
    for relative in relatives:
        destination = bundle / "evidence" / relative
        _mkdir_private_tree(bundle, destination.parent)
        content = _read_source_file(repo_root, relative, label, data_dir=data_dir)
        destination.write_bytes(content)
        destination.chmod(0o600)
        result[relative] = {
            "bundle_path": destination.relative_to(bundle).as_posix(),
            "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    return result


def _copy_evidence(
    repo_root: Path, bundle: Path, *, data_dir: Path,
) -> dict[str, dict]:
    return _copy_files(
        repo_root, bundle, EVIDENCE_FILES, "prospective evidence", data_dir=data_dir,
    )


def _copy_operational_artifacts(
    repo_root: Path, bundle: Path, latest_price_date: object, *, data_dir: Path,
) -> dict[str, dict]:
    return _copy_files(
        repo_root,
        bundle,
        _operational_files(latest_price_date),
        "operational artifact",
        data_dir=data_dir,
    )


def _copy_optional_operational_controls(
    repo_root: Path,
    bundle: Path,
    *,
    data_dir: Path,
) -> dict[str, dict]:
    result = {}
    for relative in OPTIONAL_OPERATIONAL_CONTROL_FILES:
        try:
            content = _read_source_file(
                repo_root, relative, "operational control", data_dir=data_dir,
            )
        except SourceFileMissing:
            continue
        destination = bundle / "evidence" / relative
        _mkdir_private_tree(bundle, destination.parent)
        destination.write_bytes(content)
        destination.chmod(0o600)
        result[relative] = {
            "bundle_path": destination.relative_to(bundle).as_posix(),
            "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    return result


def _copy_generation_cohort(
    info: SnapshotInfo, bundle: Path,
) -> dict[str, dict[str, dict]]:
    copied: dict[str, dict[str, dict]] = {}
    generation_root = info.manifest_path.parent
    for section in (
        "prospective_evidence", "operational_artifacts", "operational_controls",
    ):
        copied[section] = {}
        for relative, record in sorted(info.cohort.get(section, {}).items()):
            source = generation_root / record["path"]
            try:
                content = source.read_bytes()
            except OSError as exc:
                raise BackupError(f"generation cohort is unreadable: {relative}") from exc
            if (
                len(content) != record["size_bytes"]
                or hashlib.sha256(content).hexdigest() != record["sha256"]
            ):
                raise BackupError(f"generation cohort changed while copying: {relative}")
            destination = bundle / "evidence" / relative
            _mkdir_private_tree(bundle, destination.parent)
            destination.write_bytes(content)
            destination.chmod(0o600)
            copied[section][relative] = {
                "bundle_path": destination.relative_to(bundle).as_posix(),
                "size_bytes": len(content),
                "sha256": record["sha256"],
            }
    return copied


RESTORE_MEMORY_LIMIT = "4GB"
RESTORE_THREADS = 4


def _restore_generation(info: SnapshotInfo, destination: Path) -> dict:
    """Materialize a complete ordinary DuckDB from one pinned generation."""
    _require_recorded_duckdb_version(info.duckdb_version, "generation")
    if os.path.lexists(destination):
        raise BackupError("generation restore destination already exists")
    duckdb.connect(str(destination), config={
        "storage_compatibility_version": DUCKDB_STORAGE_VERSION,
    }).close()
    # DuckDB's main header starts with a checksum, then DUCK and the 64-bit format ID.
    # Keep the cheap physical seed for current generations, not a legacy format on a new DB.
    with info.path.open("rb") as src, destination.open("rb") as dst:
        same_format = src.read(20)[8:] == dst.read(20)[8:]
    if same_format:
        shutil.copyfile(info.path, destination)
    destination.chmod(0o600)
    connection = duckdb.connect(str(destination))
    spill = None
    try:
        # The parent may be an anchored /proc/self/fd/N path. Its children live
        # on the backup volume; its lexical parent is procfs, which cannot spill.
        spill = tempfile.mkdtemp(prefix=".restore-spill-", dir=destination.parent)
        # Bounded like publication: DuckDB's default lets the cold-table rebuild cache
        # toward 80% of host memory (10.7 GB RSS on the 12 GB store copy).
        connection.execute(f"SET memory_limit='{RESTORE_MEMORY_LIMIT}'")
        connection.execute(f"SET threads={RESTORE_THREADS}")
        connection.execute(f"SET temp_directory={_sql_string(str(spill))}")
        connection.execute(
            f"ATTACH {_sql_string(str(info.path))} AS generation_source (READ_ONLY)"
        )
        if not same_format:
            target = _identifier(connection.execute("SELECT current_database()").fetchone()[0])
            connection.execute(f"COPY FROM DATABASE generation_source TO {target}")
        for qualified_name, spec in sorted(info.cold_tables.items()):
            schema, table = qualified_name.split(".", 1)
            qualified = ".".join(map(_identifier, (schema, table)))
            connection.execute(f"DROP VIEW {qualified}")
            connection.execute(spec["create_sql"])
            # One committed insert per cold part, in the view's part order: a single
            # whole-table insert cannot commit under the memory cap.
            paths = [
                str(info.path.parent / record["path"])
                for record in info.parts if record["table"] == qualified_name
            ]
            for path in paths:
                connection.execute(
                    f"INSERT INTO {qualified} SELECT * FROM read_parquet({_sql_string(path)})"
                )
            # Count the manifest's own files: the published view names absolute paths, which
            # do not exist once a generation is restored in another folder or on another host.
            expected = sum(
                connection.execute(
                    f"SELECT COUNT(*) FROM read_parquet({_sql_string(path)})"
                ).fetchone()[0]
                for path in paths
            )
            restored = connection.execute(f"SELECT COUNT(*) FROM {qualified}").fetchone()[0]
            if restored != expected:
                raise BackupError(f"restored cold table row count differs: {qualified_name}")
            for sql in spec["indexes"]:
                connection.execute(sql)
        connection.execute("DETACH generation_source")
        connection.execute("CHECKPOINT")
        snapshot = database_snapshot(connection, connection.execute(
            "SELECT current_database()"
        ).fetchone()[0])
        schema_identity = _generation_schema_identity(connection)
    except duckdb.Error as exc:
        raise BackupError(f"generation restore failed: {exc}") from exc
    finally:
        connection.close()
        if spill is not None:
            shutil.rmtree(spill)
    if snapshot != info.source_snapshot:
        raise BackupError("restored generation invariants do not match its source")
    if schema_identity != {
        "database_schema_id": info.database_schema_id,
        "catalog_sha256": info.catalog_sha256,
    }:
        raise BackupError("restored generation schema identity does not match its source")
    return snapshot


def _require_generation_restore_space(directory: Path, info: SnapshotInfo) -> None:
    serialized = int(info.size_bytes or 0) + sum(
        int(record["size_bytes"]) for record in info.parts
    )
    required = MIN_FREE_BYTES + 2 * serialized
    if shutil.disk_usage(directory).free < required:
        raise BackupError(
            "backup requires the 70-GiB reserve plus generation restore and spill space"
        )


def _generation_identity(info: SnapshotInfo) -> dict:
    return {
        "generation_id": info.generation_id,
        "manifest_sha256": info.manifest_sha256,
        "as_of": info.as_of.isoformat(),
        "database_schema_id": info.database_schema_id,
        "catalog_sha256": info.catalog_sha256,
    }


def _generation_schema_identity(connection: duckdb.DuckDBPyConnection) -> dict:
    try:
        return require_compatible_schema(connection)
    except SchemaIdentityError as exc:
        raise BackupError(str(exc)) from exc


def _require_live_source_schema(source: Path) -> bool:
    """Verify a versioned primary's live catalog before trusting its generation."""
    try:
        connection = duckdb.connect(str(source), read_only=True)
        try:
            versioned = connection.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema='main' AND table_name='schema_migrations'"
            ).fetchone() is not None
            if versioned:
                require_compatible_schema(connection)
            return versioned
        finally:
            connection.close()
    except (duckdb.Error, OSError, SchemaIdentityError) as exc:
        raise BackupError(f"live primary schema is incompatible or unavailable: {exc}") from exc


def _source_location(repo_root: Path, source: Path) -> dict:
    try:
        relative = source.relative_to(repo_root)
    except ValueError:
        return {"kind": "external", "path": None}
    return {"kind": "repository-relative", "path": relative.as_posix()}


def _release_summary(repo_root: Path, source: Path, database_read_path: Path) -> dict:
    manifest = release_manifest.build_manifest(
        repo_root, source, _database_read_path=database_read_path
    )
    return {
        "status": manifest["status"],
        "release_eligible": manifest["release_eligible"],
        "manifest_sha256": manifest["manifest_sha256"],
        "git_sha": manifest["git"]["sha"],
        "working_tree_sha256": manifest["git"]["working_tree"]["sha256"],
        "research_runtime": manifest["research_runtime"],
    }


def _manifest_body(
    repo_root: Path,
    data_dir: Path,
    source: Path,
    database_read_path: Path,
    bundle: Path,
    snapshot: dict,
) -> dict:
    database = bundle / DATABASE_FILENAME
    return {
        "schema_version": SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_database": _source_location(repo_root, source),
        "database": {
            "filename": DATABASE_FILENAME,
            "size_bytes": database.stat().st_size,
            "sha256": _sha256(database),
            "snapshot": snapshot,
            "duckdb_version": duckdb.__version__,
        },
        "prospective_evidence": _copy_evidence(
            repo_root, bundle, data_dir=data_dir,
        ),
        "operational_artifacts": _copy_operational_artifacts(
            repo_root, bundle, snapshot["latest_price_date"], data_dir=data_dir,
        ),
        "operational_controls": _copy_optional_operational_controls(
            repo_root, bundle, data_dir=data_dir,
        ),
        "release_identity": _release_summary(repo_root, source, database_read_path),
    }


def _generation_manifest_body(
    repo_root: Path,
    source: Path,
    database_read_path: Path,
    bundle: Path,
    snapshot: dict,
    info: SnapshotInfo,
    cohort: dict[str, dict[str, dict]],
) -> dict:
    database = bundle / DATABASE_FILENAME
    return {
        "schema_version": GENERATION_SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_database": _source_location(repo_root, source),
        "database": {
            "filename": DATABASE_FILENAME,
            "size_bytes": database.stat().st_size,
            "sha256": _sha256(database),
            "snapshot": snapshot,
            "duckdb_version": duckdb.__version__,
        },
        "prospective_evidence": cohort["prospective_evidence"],
        "operational_artifacts": cohort["operational_artifacts"],
        "operational_controls": cohort["operational_controls"],
        "release_identity": _release_summary(repo_root, source, database_read_path),
        "generation": _generation_identity(info),
    }


def create_backup(
    repo_root: Path, source: Path, destination: Path, *, data_dir: Path | None = None,
) -> dict:
    """Create, verify, and atomically publish a new local recovery bundle."""
    repo_root = repo_root.resolve()
    data_dir = Path(os.path.abspath(
        DATA_DIR if data_dir is None and repo_root == REPO_ROOT.resolve()
        else repo_root / "data" if data_dir is None
        else data_dir
    ))
    source = source.resolve()
    if os.path.lexists(destination):
        raise BackupError("backup destination already exists; refusing to overwrite")
    destination = destination.absolute()
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination = destination.parent.resolve(strict=True) / destination.name
    except OSError as exc:
        raise BackupError("backup destination parent is unavailable") from exc
    if os.path.lexists(destination):
        raise BackupError("backup destination already exists; refusing to overwrite")
    if destination == repo_root or repo_root in destination.parents:
        raise BackupError("backup destination must be outside the repository")
    with _open_destination_parent(destination.parent) as parent_fd:
        _reap_abandoned_bundles(parent_fd, destination.name)
        temporary_name, temporary_fd = _make_temporary_bundle(parent_fd, destination.name)
        published = False
        try:
            temporary = _descriptor_path(temporary_fd)
            with _exclusive_backup_window(repo_root):
                versioned = _require_live_source_schema(source)
                try:
                    generation_pin = pin_latest_generation(
                        source, newer_than_database=True,
                    )
                except GenerationError as exc:
                    generation_pin = None
                    if versioned:
                        raise BackupError(str(exc)) from exc
            if generation_pin is not None:
                with generation_pin as generation:
                    _require_generation_restore_space(destination.parent, generation)
                    database = temporary / DATABASE_FILENAME
                    snapshot = _restore_generation(generation, database)
                    database.chmod(0o600)
                    cohort = _copy_generation_cohort(generation, temporary)
                    body = _generation_manifest_body(
                        repo_root,
                        source,
                        database,
                        temporary,
                        snapshot,
                        generation,
                        cohort,
                    )
                    manifest = {**body, "manifest_sha256": canonical_sha256(body)}
                    manifest_path = temporary / MANIFEST_FILENAME
                    write_text_atomic(
                        manifest_path,
                        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                    )
                    manifest_path.chmod(0o600)
                    result = _verify_backup_at_descriptor(temporary_fd)
                    _sync_bundle(temporary, temporary_fd)
                    _require_destination_parent_identity(
                        destination.parent, parent_fd, published=False
                    )
                    _require_temporary_bundle_identity(
                        parent_fd, temporary_name, temporary_fd
                    )
                    _publish_no_replace(parent_fd, temporary_name, destination.name)
                    published = True
                    _sync_directory_fd(parent_fd, label="backup parent directory")
                    _require_destination_parent_identity(
                        destination.parent, parent_fd, published=True
                    )
            else:
                with _exclusive_backup_window(repo_root):
                    # Checked inside the window, so a snapshot cannot spend the same space.
                    # (A generation restore checks its own reserve above.)
                    try:
                        store_limits.require_free_space(
                            destination.parent, purpose="create a store backup",
                            need_bytes=store_limits.file_bytes(source),
                        )
                    except store_limits.DiskSpaceError as exc:
                        raise BackupError(str(exc)) from exc
                    backup_source = source
                    with _open_source_database(backup_source) as (
                        source_parent_fd,
                        source_fd,
                        source_initial,
                    ):
                        source_read_path = _descriptor_path(source_fd)
                        source_initial_wal = _wal_identity(
                            source_parent_fd, backup_source.name,
                        )
                        database = temporary / DATABASE_FILENAME
                        with _open_source_wal(source_parent_fd, backup_source.name) as wal:
                            snapshot = _copy_database_file(source_read_path, database, wal)
                        database.chmod(0o600)
                        _require_source_database_identity(
                            backup_source, source_parent_fd, source_fd, source_initial,
                            source_initial_wal,
                        )
                        body = _manifest_body(
                            repo_root,
                            data_dir,
                            backup_source,
                            source_read_path,
                            temporary,
                            snapshot,
                        )
                        manifest = {**body, "manifest_sha256": canonical_sha256(body)}
                        manifest_path = temporary / MANIFEST_FILENAME
                        write_text_atomic(
                            manifest_path,
                            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                        )
                        manifest_path.chmod(0o600)
                        result = _verify_backup_at_descriptor(temporary_fd)
                        _sync_bundle(temporary, temporary_fd)
                        _require_source_database_identity(
                            backup_source, source_parent_fd, source_fd, source_initial,
                            source_initial_wal,
                        )
                        _require_destination_parent_identity(
                            destination.parent, parent_fd, published=False
                        )
                        _require_temporary_bundle_identity(
                            parent_fd, temporary_name, temporary_fd
                        )
                        _publish_no_replace(parent_fd, temporary_name, destination.name)
                        published = True
                        _sync_directory_fd(parent_fd, label="backup parent directory")
                        _require_source_database_identity(
                            backup_source, source_parent_fd, source_fd, source_initial,
                            source_initial_wal,
                        )
                        _require_destination_parent_identity(
                            destination.parent, parent_fd, published=True
                        )
        finally:
            try:
                # The tag binds the old hidden name, so it is inert after the
                # rename. Never modify a published inode beneath a verifier.
                if not published:
                    _remove_temporary_bundle(parent_fd, temporary_name, temporary_fd)
            finally:
                os.close(temporary_fd)
    return {**result, "bundle": str(destination)}


def _load_manifest(bundle: Path) -> tuple[dict, str]:
    manifest_path = bundle / MANIFEST_FILENAME
    if manifest_path.is_symlink():
        raise BackupError("backup manifest must be a regular file, not a symlink")
    _require_private(manifest_path, directory=False, label="backup manifest")
    try:
        manifest = load_object(manifest_path)
    except (OSError, ValueError) as exc:
        raise BackupError(f"backup manifest is unreadable: {exc}") from exc
    recorded_hash = manifest.pop("manifest_sha256", None)
    if recorded_hash != canonical_sha256(manifest):
        raise BackupError("backup manifest hash does not match its contents")
    schema_version = manifest.get("schema_version")
    if (
        isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version not in SUPPORTED_SCHEMA_VERSIONS
    ):
        raise BackupError("unsupported backup manifest schema")
    _validate_manifest_metadata(manifest, schema_version)
    return manifest, recorded_hash


def _require_recorded_duckdb_version(
    recorded: str | None, label: str, *, allow_unrecorded: bool = True,
) -> None:
    """Fingerprints are only comparable under the DuckDB that recorded them.

    A bundle that records no version refuses unless the operator passes
    ``--allow-unrecorded-duckdb-version`` after confirming which DuckDB wrote it.
    """
    if recorded is None:
        if allow_unrecorded:
            return
        raise BackupError(
            f"the {label} records no DuckDB version, so its fingerprints may come from "
            f"another DuckDB; confirm the writer's version is {duckdb.__version__} and pass "
            "--allow-unrecorded-duckdb-version"
        )
    if recorded != duckdb.__version__:
        raise BackupError(
            f"DuckDB version differs: the {label} was fingerprinted under {recorded}, "
            f"this verifier runs {duckdb.__version__}; verify with {recorded}"
        )


def _verify_database(
    bundle: Path, manifest: dict, *, allow_unrecorded_duckdb_version: bool = False,
) -> tuple[dict, dict]:
    database = bundle / DATABASE_FILENAME
    expected = manifest["database"]
    if database.is_symlink():
        raise BackupError("backup database must be a regular file, not a symlink")
    _require_private(database, directory=False, label="backup database")
    if not database.is_file():
        raise BackupError("backup database is missing")
    if database.stat().st_size != expected["size_bytes"] or _sha256(database) != expected["sha256"]:
        raise BackupError("backup database file integrity check failed")
    _require_recorded_duckdb_version(
        expected.get("duckdb_version"), "backup",
        allow_unrecorded=allow_unrecorded_duckdb_version,
    )
    try:
        connection = duckdb.connect(str(database), read_only=True)
        try:
            actual_snapshot = database_snapshot(connection, connection.execute(
                "SELECT current_database()"
            ).fetchone()[0])
        finally:
            connection.close()
    except duckdb.Error as exc:
        raise BackupError(f"backup database is unreadable: {exc}") from exc
    expected_snapshot = expected["snapshot"]
    comparable_snapshot = {
        key: value for key, value in actual_snapshot.items() if key in expected_snapshot
    }
    if comparable_snapshot != expected_snapshot:
        raise BackupError("backup database invariants do not match its manifest")
    return expected, actual_snapshot


def _bundled_file_path(bundle: Path, relative: str, record: dict, label: str) -> Path:
    bundle_path = record["bundle_path"]
    path = bundle / bundle_path
    current = bundle
    for part in Path(bundle_path).parts:
        current /= part
        if current.is_symlink():
            raise BackupError(f"{label} must not use symlinks: {relative}")
    return path


def _verify_file_records(bundle: Path, records: dict, label: str) -> None:
    for relative, expected_file in records.items():
        path = _bundled_file_path(bundle, relative, expected_file, label)
        _require_private(path, directory=False, label=f"{label} {relative}")
        if (
            path.stat().st_size != expected_file["size_bytes"]
            or _sha256(path) != expected_file["sha256"]
        ):
            raise BackupError(f"{label} integrity check failed: {relative}")


def _verify_evidence(bundle: Path, manifest: dict) -> dict:
    evidence = manifest["prospective_evidence"]
    _verify_file_records(bundle, evidence, "prospective evidence")
    return evidence


def _verify_operational_artifacts(bundle: Path, manifest: dict) -> dict:
    artifacts = manifest.get("operational_artifacts", {})
    _verify_file_records(bundle, artifacts, "operational artifact")
    return artifacts


def _verify_operational_controls(bundle: Path, manifest: dict) -> dict:
    controls = manifest.get("operational_controls", {})
    _verify_file_records(bundle, controls, "operational control")
    return controls


def _verify_exact_bundle_tree(bundle: Path, manifest: dict) -> None:
    expected_files = {DATABASE_FILENAME, MANIFEST_FILENAME}
    expected_files.update(
        record["bundle_path"]
        for section in (
            "prospective_evidence",
            "operational_artifacts",
            "operational_controls",
        )
        for record in manifest.get(section, {}).values()
    )
    expected_directories = set()
    for relative in expected_files:
        parent = Path(relative).parent
        while parent != Path("."):
            expected_directories.add(parent.as_posix())
            parent = parent.parent
    try:
        paths = list(bundle.rglob("*"))
    except OSError as exc:
        raise BackupError(f"backup tree is unreadable: {exc}") from exc
    actual = {path.relative_to(bundle).as_posix() for path in paths}
    if actual != expected_files | expected_directories:
        raise BackupError("backup tree has unexpected or missing entries")
    for path in paths:
        relative = path.relative_to(bundle).as_posix()
        if path.is_symlink():
            raise BackupError(f"backup tree must not use symlinks: {relative}")
        _require_private(
            path,
            directory=relative in expected_directories,
            label=f"backup path {relative}",
        )


def _verify_operational_consistency(bundle: Path, manifest: dict) -> None:
    if manifest["schema_version"] == 1:
        return
    latest = date.fromisoformat(manifest["database"]["snapshot"]["latest_price_date"])
    data_dir = bundle / "evidence" / "data"
    try:
        meta = loads_object(_read_source_file(
            bundle / "evidence", "data/_meta.json", "operational artifact"
        ))
        connection = duckdb.connect(str(bundle / DATABASE_FILENAME), read_only=True)
        try:
            result = nightly_monitor.validate_snapshot(
                meta, connection, latest, data_dir=data_dir
            )
        finally:
            connection.close()
    except (OSError, ValueError, duckdb.Error) as exc:
        raise BackupError(f"operational artifacts are unreadable: {exc}") from exc
    if result.get("status") != "current":
        reason = result.get("reason", result.get("status", "invalid"))
        raise BackupError(
            f"operational artifacts do not match backup database: {reason}"
        )


def _verify_backup(bundle: Path, *, allow_unrecorded_duckdb_version: bool = False) -> dict:
    """Verify through a caller-owned descriptor-rooted bundle path."""
    _require_private(bundle, directory=True, label="backup bundle")
    manifest, recorded_hash = _load_manifest(bundle)
    expected, actual_snapshot = _verify_database(
        bundle, manifest, allow_unrecorded_duckdb_version=allow_unrecorded_duckdb_version,
    )
    evidence = _verify_evidence(bundle, manifest)
    operational = _verify_operational_artifacts(bundle, manifest)
    controls = _verify_operational_controls(bundle, manifest)
    _verify_exact_bundle_tree(bundle, manifest)
    _verify_operational_consistency(bundle, manifest)
    return {
        "status": "ok",
        "bundle": str(bundle),
        "manifest_sha256": recorded_hash,
        "database_sha256": expected["sha256"],
        "database_size_bytes": expected["size_bytes"],
        "database_snapshot_sha256": canonical_sha256(actual_snapshot),
        "source_database": manifest["source_database"],
        "table_count": actual_snapshot["table_count"],
        "evidence_file_count": len(evidence),
        "operational_artifact_count": len(operational),
        "operational_control_count": len(controls),
    }


def _verify_backup_at_descriptor(
    bundle_fd: int, *, allow_unrecorded_duckdb_version: bool = False,
) -> dict:
    """Verify a bundle through its retained directory descriptor."""
    bundle = _descriptor_path(bundle_fd)
    opened = os.fstat(bundle_fd)
    if not stat.S_ISDIR(opened.st_mode):
        raise BackupError("temporary backup bundle has an unexpected file type")
    return _verify_backup(
        bundle, allow_unrecorded_duckdb_version=allow_unrecorded_duckdb_version,
    )


def verify_backup(bundle: Path, *, allow_unrecorded_duckdb_version: bool = False) -> dict:
    """Verify a recovery bundle without changing it or the active database."""
    with _open_bundle_for_verification(bundle) as (
        requested,
        parent_fd,
        bundle_fd,
        initial,
    ):
        descriptor_root = _descriptor_path(bundle_fd)
        initial_tree = _bundle_tree_identity(descriptor_root)
        result = _verify_backup_at_descriptor(
            bundle_fd, allow_unrecorded_duckdb_version=allow_unrecorded_duckdb_version,
        )
        if _bundle_tree_identity(descriptor_root) != initial_tree:
            raise BackupError("backup bundle changed during verification")
        _require_verified_bundle_identity(requested, parent_fd, bundle_fd, initial)
    return {**result, "bundle": str(requested)}


def _resolve_from_repo(repo_root: Path, path: Path) -> Path:
    return path if path.is_absolute() else repo_root / path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    subparsers = parser.add_subparsers(dest="command", required=True)
    create = subparsers.add_parser("create", help="create a new recovery bundle")
    create.add_argument("destination", type=Path)
    create.add_argument("--source", type=Path, default=DEFAULT_DB)
    unrecorded_help = (
        "accept a bundle whose manifest records no DuckDB version (written before versions "
        "were recorded); only after confirming the writer ran this DuckDB"
    )
    verify = subparsers.add_parser("verify", help="verify an existing recovery bundle")
    verify.add_argument("bundle", type=Path)
    verify.add_argument("--allow-unrecorded-duckdb-version", action="store_true",
                        help=unrecorded_help)
    remote = subparsers.add_parser(
        "remote-restore-drill",
        help="fetch and verify the exact remote backup commit without retaining scratch DBs",
    )
    remote.add_argument("remote")
    remote.add_argument("commit")
    remote.add_argument("receipt", type=Path)
    remote.add_argument("--scratch-parent", type=Path, required=True)
    remote.add_argument("--rpo-hours", type=float, default=24)
    remote.add_argument("--allow-unrecorded-duckdb-version", action="store_true",
                        help=unrecorded_help)
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()
    try:
        if args.command == "create":
            result = create_backup(
                repo_root,
                _resolve_from_repo(repo_root, args.source),
                _resolve_from_repo(repo_root, args.destination),
            )
        elif args.command == "verify":
            result = verify_backup(
                _resolve_from_repo(repo_root, args.bundle),
                allow_unrecorded_duckdb_version=args.allow_unrecorded_duckdb_version,
            )
        else:
            result = remote_restore_drill(
                args.remote,
                args.commit,
                _resolve_from_repo(repo_root, args.receipt),
                scratch_parent=args.scratch_parent,
                rpo_hours=args.rpo_hours,
                allow_unrecorded_duckdb_version=args.allow_unrecorded_duckdb_version,
            )
    except (BackupError, OSError) as exc:
        print(json.dumps({"status": "failed", "reason": str(exc)}, sort_keys=True))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
