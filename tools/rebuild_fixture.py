"""Generate a non-market input for the private segmented restore, not an operational store."""
from __future__ import annotations

import argparse
import os
import runpy
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

import duckdb

from engine import schema_migrations
from engine.lib import db
from engine.lib.settings import DUCKDB_STORAGE_VERSION
from tools import backup_database

FIXTURE_TABLES = ("jobs", "portfolios", "sim_orders")
FIXTURE_MARKER = (1, "rebuild_fixture", "done")


def create_export(output: Path, export: Callable) -> None:
    """Drive the reviewed private exporter using an in-memory source; publish once."""
    if os.path.lexists(output):
        raise FileExistsError(f"fixture destination already exists: {output}")
    if f"v{duckdb.__version__}" != DUCKDB_STORAGE_VERSION:
        raise ValueError(f"fixture needs DuckDB {DUCKDB_STORAGE_VERSION}")
    parent = output.parent.resolve(strict=True)
    baseline = schema_migrations.migrations()[0].module.BASELINE_TABLES
    with backup_database._open_destination_parent(parent) as fd, tempfile.TemporaryDirectory(
        prefix=".fixture-export-", dir=parent,
    ) as stage:
        with db.connect(":memory:") as con:
            for table in FIXTURE_TABLES:
                con.execute(baseline[table])
            con.execute("INSERT INTO jobs (id,kind,state) VALUES (?, ?, ?)", FIXTURE_MARKER)
            database = con.execute("SELECT current_database()").fetchone()[0]
            export(con, database, Path(stage), "fixture")
        backup_database._publish_no_replace(fd, Path(stage).name, output.name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exporter", required=True, type=Path,
                        help="reviewed store_export.py from the private backup checkout")
    parser.add_argument("--output", required=True, type=Path, help="new export directory")
    parser.add_argument("--apply", action="store_true", help="generate the fixture")
    args = parser.parse_args(argv)
    if not args.apply:
        print(f"dry run: generate a three-table fixture at {args.output}")
        return 0
    try:
        if args.exporter.name != "store_export.py" or not args.exporter.is_file():
            raise ValueError("expected a reviewed store_export.py")
        if os.path.lexists(args.output):
            raise FileExistsError(f"fixture destination already exists: {args.output}")
        export = runpy.run_path(str(args.exporter))["export"]
        create_export(args.output, export)
    except (OSError, ValueError, KeyError, duckdb.Error, backup_database.BackupError) as exc:
        print(f"fixture refused: {exc}", file=sys.stderr)
        return 1
    print(f"created fixture export at {args.output}; use the private restore.py to verify it")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
