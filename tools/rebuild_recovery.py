"""Internal stages of the offline rebuild; never run a job or enable a service."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

import duckdb

from engine.lib import db, store_limits
from engine.lib.settings import DUCKDB_STORAGE_VERSION, REPO_ROOT
from engine.lib.snapshots import pin_latest_generation
from tools import backup_database as backup
from tools import publish_snapshot

SECTIONS = ("prospective_evidence", "operational_artifacts", "operational_controls")


class Refused(RuntimeError):
    """A public-safe refusal. Private script output and rows never enter the report."""


def require(condition, message):
    if not condition:
        raise Refused(message)


def _digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _header(path):
    require(not path.is_symlink() and path.is_file(), "missing regular database")
    with path.open("rb") as source:
        header = source.read(20)
    require(header[8:12] == b"DUCK", "invalid database header")
    return int.from_bytes(header[12:20], "little")


def _child(args, *, extra=None):
    fd = os.environ.get("REBUILD_WORKSPACE_FD")
    result = subprocess.run([sys.executable, "-B", "-s", *args], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env={**os.environ, **(extra or {})}, check=False,
                            pass_fds=() if fd is None else (int(fd),))
    require(result.returncode == 0, "private restore or replay command failed")


def _export_inputs(root):
    manifest = json.loads((root / "engine/manifest.json").read_bytes())
    require(manifest.get("duckdb_version") == duckdb.__version__, "export DuckDB version mismatch")
    api = runpy.run_path(str(root / "store_export.py"))
    require(api.get("STORAGE_VERSION") == DUCKDB_STORAGE_VERSION, "compact restore code missing")
    require(isinstance(manifest.get("tables"), dict) and manifest["tables"], "invalid table manifest")
    return manifest, api


def _v4(manifest, expected):
    body = dict(manifest)
    recorded = body.pop("manifest_sha256", None)
    require(expected and recorded == expected == backup.canonical_sha256(body),
            "backup manifest identity mismatch")
    require(body.get("schema_version") == 4, "a complete v4 bundle is required")
    backup._validate_manifest_metadata(body, 4)
    require(body["database"].get("duckdb_version") == duckdb.__version__,
            "bundle DuckDB version mismatch")
    return body


def _copy_evidence(root, host, records=None):
    if records is None:
        allowed = set(backup.EVIDENCE_FILES + backup.OPERATIONAL_STATIC_FILES
                      + backup.OPTIONAL_OPERATIONAL_CONTROL_FILES)
        records = {}
        for path in root.rglob("*"):
            require(not path.is_symlink(), "invalid evidence path")
            if path.is_dir():
                continue
            rel = path.relative_to(root).as_posix()
            require(rel in allowed or re.fullmatch(r"data/screens/\d{4}-\d{2}-\d{2}\.(csv|md)", rel),
                    "unrecognized export evidence file")
            records[rel] = None
    for rel, record in records.items():
        content = backup._read_source_file(root, rel, "cohort")
        require(record is None or hashlib.sha256(content).hexdigest() == record["sha256"],
                "cohort identity mismatch")
        dest = host / rel
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with dest.open("xb") as file:
            file.write(content)


def _restore(host, primary, args):
    require(not any(host.iterdir()), "occupied restore host")
    if args.bundle is not None:
        bundle = args.bundle
        body = _v4(json.loads((bundle / "manifest.json").read_bytes()), args.bundle_sha256)
        checked = backup.verify_backup(bundle)
        require(checked["manifest_sha256"] == args.bundle_sha256, "verified bundle changed")
        source = bundle / backup.DATABASE_FILENAME
        native = _header(source) == 68
        store_limits.require_free_space(host, purpose="restore bundle",
                                        need_bytes=source.stat().st_size * (1 if native else 2))
        primary.parent.mkdir(mode=0o700)
        if native:
            with source.open("rb") as reader, primary.open("xb") as writer:
                shutil.copyfileobj(reader, writer, length=1024 * 1024)
            require(_digest(primary) == checked["database_sha256"], "restored bundle bytes differ")
        else:
            require(backup._copy_database(source, primary) == body["database"]["snapshot"],
                    "converted bundle differs")
        _copy_evidence(bundle / "evidence", host,
                       {rel: rec for section in SECTIONS for rel, rec in body[section].items()})
        tables = checked["table_count"]
    else:
        manifest, _ = _export_inputs(args.backup)
        export = args.backup / "engine"
        parquet_bytes = sum(p.stat().st_size for p in (export / "tables").rglob("*.parquet"))
        store_limits.require_free_space(host, purpose="restore segmented export",
                                        need_bytes=3 * parquet_bytes)
        primary.parent.mkdir(mode=0o700)
        with tempfile.TemporaryDirectory(dir=host) as spill:
            _child([args.backup / "restore.py", export, primary], extra={"TMPDIR": spill})
        _copy_evidence(export / "evidence", host)
        tables = len(manifest["tables"])
    require(_header(primary) == 68, "restored database is not format 68")
    return {"tables": tables}


def _verify(host, primary, args):
    require(_header(primary) == 68, "restored database is not format 68")
    with db.connect(primary, read_only=True, wait_s=0) as con:
        if args.bundle is None:
            manifest, api = _export_inputs(args.backup)
            names = {r[0] for r in con.execute(
                "SELECT table_name FROM duckdb_tables() WHERE NOT internal AND NOT temporary"
            ).fetchall()}
            require(names == set(manifest["tables"]), "restored table names differ")
            for name, row in manifest["tables"].items():
                actual = api["checksum"](con, api["quote"](name), row["columns"])
                require(actual == row["checksum"] and actual[0] == row["rows"],
                        "restored table differs from export")
        identity = db.require_compatible_database_schema(con)
        snapshot = backup.database_snapshot(con, con.execute("SELECT current_database()").fetchone()[0])
        cohort = publish_snapshot._capture_cohort(host, snapshot)
        check = backup.nightly_monitor.validate_snapshot(
            json.loads(cohort["operational_artifacts"]["data/_meta.json"]), con,
            date.fromisoformat(snapshot["latest_price_date"]), data_dir=host / "data",
        )
        require(check.get("status") == "current", "inconsistent nightly cohort")
    if args.bundle is None:
        companion = args.backup / "engine/bundle-manifest.json"
        require(companion.is_file(), "no companion binds the exported catalog, sequences and cohort")
        manifest = json.loads(companion.read_bytes())
        body = _v4(manifest, manifest.get("manifest_sha256"))  # the fetch binds this file to Git
    else:
        body = _v4(json.loads((args.bundle / "manifest.json").read_bytes()), args.bundle_sha256)
    require(body["database"]["snapshot"] == snapshot, "restored operational snapshot differs")
    require(all(identity[k] == body["generation"][k] for k in ("database_schema_id", "catalog_sha256")),
            "restored catalog identity differs")
    for section in SECTIONS:
        require(set(cohort[section]) == set(body[section])
                and all(hashlib.sha256(content).hexdigest() == body[section][path]["sha256"]
                        for path, content in cohort[section].items()), "restored cohort differs")
    return {"tables": snapshot["table_count"]}


def _generation(host, primary, args):
    expected = args.expect_generation
    if args.stage == "publish" and expected is None:
        result = publish_snapshot.publish_snapshot(host, primary)
        expected = result.get("generation_id")
        require(expected, "no new generation published")
    with pin_latest_generation(primary, newer_than_database=True) as info:
        require(expected and info.generation_id == expected, "wrong published generation")
        if args.stage == "compare":
            ref, out = args.reference, args.output
            require(ref is not None and not ref.is_symlink() and ref.is_file()
                    and _digest(ref) == args.reference_sha256, "decision reference identity mismatch")
            require(out is not None and not os.path.lexists(out), "occupied or unspecified comparison output")
            _child([REPO_ROOT / "docs/history/repro_replay_asof.py", info.path, out],
                   extra={"PYTHONPATH": str(REPO_ROOT), "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"})
            decisions = out / "decisions.json"
            require(not decisions.is_symlink() and decisions.is_file()
                    and ref.read_bytes() == decisions.read_bytes()
                    and _digest(decisions) == args.reference_sha256, "decision bytes differ")
    return {"generation": expected}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("restore", "verify", "publish", "compare"))
    for flag in ("host", "backup", "bundle", "reference", "output"):
        parser.add_argument(f"--{flag}", type=Path, required=flag in ("host", "backup"))
    for flag in ("bundle-sha256", "reference-sha256", "expect-generation"):
        parser.add_argument(f"--{flag}")
    args = parser.parse_args(argv)
    try:
        host = args.host.resolve(strict=True)
        require(not args.host.is_symlink() and host.is_dir() and not (host / ".git").exists()
                and not (host / "store").is_symlink(), "need an isolated scratch host")
        primary = host / "store/market.duckdb"
        require(not primary.is_symlink() and not (primary.parent / "snapshots").is_symlink(),
                "unexpected linked store")
        require("v" + duckdb.__version__ == DUCKDB_STORAGE_VERSION, "wrong installed DuckDB version")
        require(bool(args.bundle) == bool(args.bundle_sha256), "bundle and identity must be supplied together")
        handler = {"restore": _restore, "verify": _verify}.get(args.stage, _generation)
        result = {"ok": True, **handler(host, primary, args)}
    except Refused as exc:
        result = {"ok": False, "reason": str(exc)}
    except store_limits.DiskSpaceError:
        result = {"ok": False, "reason": "insufficient free space for required reserve"}
    except publish_snapshot.SnapshotError as exc:
        reason = ("insufficient free space for required reserve"
                  if isinstance(exc.__cause__, store_limits.DiskSpaceError)
                  else "snapshot publication refused")
        result = {"ok": False, "reason": reason}
    except db.SchemaMigrationRequired:
        result = {"ok": False, "reason": "operational catalog validation failed"}
    except Exception as exc:
        result = {"ok": False, "reason": type(exc).__name__}
    print(json.dumps({"stage": args.stage, **result}, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)  # Private row/path diagnostics are not public receipts.
    sys.exit(main())
