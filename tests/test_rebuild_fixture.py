from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import rebuild_fixture


def test_exporter_gets_only_synthetic_metadata(tmp_path, monkeypatch):
    marker = tmp_path / "must-not-open.duckdb"
    monkeypatch.setenv("TRADING_ENGINE_DB", str(marker))
    observed = {}

    def observe(con, database, directory, stamp):
        observed["tables"] = con.execute("SHOW TABLES").fetchall()
        observed["jobs"] = con.execute("SELECT id, kind, state FROM jobs").fetchall()
        observed["empty"] = [con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                             for table in ("portfolios", "sim_orders")]
        (directory / "observation.json").write_text(json.dumps([database, stamp]))

    output = tmp_path / "fixture-export"
    rebuild_fixture.create_export(output, observe)
    assert observed == {"tables": [("jobs",), ("portfolios",), ("sim_orders",)],
                        "jobs": [(1, "rebuild_fixture", "done")], "empty": [0, 0]}
    assert (output / "observation.json").is_file()
    assert list(tmp_path.iterdir()) == [output]


def test_refuses_occupied_output_and_cleans_failed_generation(tmp_path):
    output = tmp_path / "fixture-export"

    def fail(_con, _database, directory, _stamp):
        (directory / "part").touch()
        raise ValueError("no export")

    with pytest.raises(ValueError, match="no export"):
        rebuild_fixture.create_export(output, fail)
    assert not list(tmp_path.iterdir())
    output.mkdir()
    with pytest.raises(FileExistsError):
        rebuild_fixture.create_export(output, fail)
    assert not list(output.iterdir())


def test_dry_run_does_not_load_private_exporter(tmp_path):
    output = tmp_path / "fixture-export"
    exporter = Path(tmp_path, "store_export.py")
    exporter.write_text("raise AssertionError('dry run executed private code')")
    assert rebuild_fixture.main(["--exporter", str(exporter), "--output", str(output)]) == 0
    assert not output.exists()
