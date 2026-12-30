"""Restore receipts, publication identity and decision comparison on scratch inputs."""
import hashlib
import json
from pathlib import Path

import duckdb
import pytest

from tests.test_backup_database import _repo, _stamp_schema
from tests.test_backup_database import release_summary as release_summary
from tools import backup_database, publish_snapshot, rebuild_recovery


def call(stage, host, **options):
    args = [stage, "--host", str(host), "--backup", str(host.parent / "backup")]
    for name, value in options.items():
        args.extend(("--" + name.replace("_", "-"), str(value)))
    return rebuild_recovery.main(args)


def test_export_refuses_wrong_version_and_occupied_host(tmp_path, capsys):
    export = tmp_path / "backup" / "engine"
    export.mkdir(parents=True)
    (export / "manifest.json").write_text(json.dumps({"duckdb_version": "wrong"}))
    host = tmp_path / "host"
    host.mkdir()
    assert call("restore", host) == 1
    assert "version" in capsys.readouterr().out
    assert not list(host.iterdir())
    (host / "mine").touch()
    assert call("restore", host) == 1
    assert "occupied" in capsys.readouterr().out
    assert [p.name for p in host.iterdir()] == ["mine"]


@pytest.mark.slow
def test_native_round_trip_and_negative_controls(tmp_path, monkeypatch, capsys):
    root, source = _repo(tmp_path, generation=True)
    _stamp_schema(source)
    publish_snapshot.publish_snapshot(root, source)
    bundle = tmp_path / "input" / "verified"
    receipt = backup_database.create_backup(root, source, bundle)
    host = tmp_path / "host"
    host.mkdir()
    opts = dict(bundle=bundle, bundle_sha256=receipt["manifest_sha256"])
    assert call("restore", host, bundle=bundle, bundle_sha256="0" * 64) == 1
    assert not list(host.iterdir())
    assert call("restore", host, **opts) == 0
    assert call("verify", host, **opts) == 0
    assert call("publish", host) == 0
    generation = json.loads(capsys.readouterr().out.splitlines()[-1])["generation"]
    assert call("publish", host, expect_generation="wrong") == 1
    assert call("publish", host, expect_generation=generation) == 0

    ref = tmp_path / "reference.json"
    ref.write_bytes(b"{}\n")
    output = tmp_path / "replay"
    comparison = dict(reference=ref, reference_sha256=hashlib.sha256(ref.read_bytes()).hexdigest(),
                      output=output, expect_generation=generation)
    assert call("compare", host, **(comparison | {"reference_sha256": "f" * 64})) == 1
    assert call("compare", host, **(comparison | {"expect_generation": "wrong"})) == 1
    assert not output.exists()

    def fake_replay(args, **_kwargs):
        assert Path(args[-2]).name == generation + ".duckdb"
        output.mkdir()
        (output / "decisions.json").write_bytes(b"{}\n")

    monkeypatch.setattr(rebuild_recovery, "_child", fake_replay)
    assert call("compare", host, **comparison) == 0
    assert call("compare", host, **comparison) == 1
    ref.write_bytes(b"{}")  # JSON equality is not byte equality.
    output = tmp_path / "replay2"
    assert call("compare", host, **(comparison | {
        "reference_sha256": hashlib.sha256(ref.read_bytes()).hexdigest(), "output": output,
    })) == 1
    (host / "data" / "_meta.json").unlink()
    assert call("verify", host, **opts) == 1


def test_unpublished_and_wrong_physical_format_are_refused(tmp_path):
    host = tmp_path / "host"
    (host / "store").mkdir(parents=True)
    (host / "store" / "market.duckdb").write_bytes(b"not a database")
    assert call("verify", host) == 1
    assert call("publish", host, expect_generation="anything") == 1


def test_worker_child_retains_workspace_descriptor(tmp_path, monkeypatch):
    with (tmp_path / "workspace.lock").open("a") as lock:
        monkeypatch.setenv("REBUILD_WORKSPACE_FD", str(lock.fileno()))
        rebuild_recovery._child(["-c", "import os; os.write(int(os.environ['REBUILD_WORKSPACE_FD']), b'held')"])
    assert (tmp_path / "workspace.lock").read_bytes() == b"held"


@pytest.mark.parametrize("failure", ["code pin", "reserve", "restore process"])
def test_restore_preflight_and_process_refusals(tmp_path, monkeypatch, capsys, failure):
    root = tmp_path / "backup"
    (root / "engine").mkdir(parents=True)
    (root / "engine/manifest.json").write_text(json.dumps({
        "duckdb_version": duckdb.__version__, "tables": {"jobs": {}},
    }))
    version = "old" if failure == "code pin" else "v" + duckdb.__version__
    (root / "store_export.py").write_text(f"STORAGE_VERSION = {version!r}\n")
    (root / "restore.py").write_text("import sys\nprint('private diagnostic')\nsys.exit(9)\n")
    host = tmp_path / "host"
    host.mkdir()
    if failure == "reserve":
        def no_space(*_a, **_kw):
            raise rebuild_recovery.store_limits.DiskSpaceError("private path")
        monkeypatch.setattr(rebuild_recovery.store_limits, "require_free_space", no_space)
    assert call("restore", host) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["reason"] == {
        "code pin": "compact restore code missing",
        "reserve": "insufficient free space for required reserve",
        "restore process": "private restore or replay command failed",
    }[failure]
    assert not (host / "store/market.duckdb").exists()
