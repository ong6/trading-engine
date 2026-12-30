"""Atomic read-only database snapshot publication and discovery."""
from __future__ import annotations

import inspect
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from random import Random

import duckdb
import pandas as pd
import pytest

from engine import schema_migrations
from engine.lib import db as engine_db
from engine.lib import snapshots
from tools import backup_database, publish_snapshot

NOW = datetime(2026, 10, 2, 12, tzinfo=timezone.utc)


def test_publication_connections_bound_memory_and_allow_unordered_spill(tmp_path):
    with publish_snapshot._bounded(duckdb.connect(), tmp_path) as connection:
        settings = connection.execute(
            "SELECT current_setting('threads'), current_setting('preserve_insertion_order'), "
            "current_setting('memory_limit'), current_setting('temp_directory')"
        ).fetchone()
    assert settings[:2] == (1, False)
    memory_kib = int(snapshots.memory_limit_setting(settings[2]).removesuffix("KiB"))
    assert 0 < memory_kib * 1024 <= 4_000_000_000
    assert Path(settings[3]) == tmp_path / publish_snapshot.SPILL_DIRECTORY


def test_publisher_has_no_logical_whole_database_copy_path():
    source = inspect.getsource(publish_snapshot)
    assert "backup_database._copy_database(source" not in source


@pytest.mark.slow
def test_semantic_equality_multiset_property(tmp_path):
    """COUNT plus one EXCEPT ALL agrees with the exact multiset oracle."""
    capture, hot = tmp_path / "capture.duckdb", tmp_path / "hot.duckdb"
    rng = Random(25)
    domain = [(None, None), (1, None), (None, "x"), (1, "x"), (2, "y")]
    cases = [([], []), ([], domain), (domain, []),
             ([domain[0]] * 2, [domain[0]]),
             ([domain[1], domain[1]], [domain[1], domain[2]])]
    for _ in range(100):
        source = rng.choices(domain, k=rng.randrange(12))
        generated = list(source) if rng.randrange(2) else rng.choices(
            domain, k=rng.randrange(12),
        )
        rng.shuffle(generated)
        cases.append((source, generated))
    for path, side in ((capture, 0), (hot, 1)):
        with engine_db.connect(path) as con:
            for index, case in enumerate(cases):
                con.execute(f"CREATE TABLE t{index}(i INTEGER, s VARCHAR)")
                if case[side]:
                    con.executemany(f"INSERT INTO t{index} VALUES (?, ?)", case[side])
    for index, (source, generated) in enumerate(cases):
        # The supplied census is deliberately wrong: actual COUNT(*) must prove cardinality.
        counts = {f"main.t{index}": len(source) + 7}
        if Counter(source) == Counter(generated):
            metrics = publish_snapshot._verify_semantic_equality(capture, hot, counts, set(counts))
            assert metrics["rows"] == len(source)
        else:
            with pytest.raises(publish_snapshot.SnapshotError, match="differs from source"):
                publish_snapshot._verify_semantic_equality(capture, hot, counts, set(counts))


def test_writer_wins_lock_before_capture_keeps_previous_generation(tmp_path):
    import fcntl

    root, source = _repo(tmp_path)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    with (root / ".nightly.lock").open("a") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(publish_snapshot.SnapshotError, match="active process holds"):
            publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))
    assert os.readlink(source.parent / "snapshots" / snapshots.LATEST_NAME) == first["snapshot"]


def test_publication_tail_allows_writer_and_keeps_generation_lock(tmp_path, monkeypatch):
    import fcntl

    root, source = _repo(tmp_path)
    build = publish_snapshot._build_hot_database

    def build_after_write(*args):
        with (root / ".nightly.lock").open("a") as writer_lock:
            fcntl.flock(writer_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with duckdb.connect(str(source)) as writer:
                writer.execute("INSERT INTO jobs (id,state) VALUES (99,'done')")
        with (source.parent / "snapshots/.generation-publish.lock").open("a") as publication:
            with pytest.raises(BlockingIOError):
                fcntl.flock(publication, fcntl.LOCK_EX | fcntl.LOCK_NB)
        build(*args)

    monkeypatch.setattr(publish_snapshot, "_build_hot_database", build_after_write)
    manifest = publish_snapshot.publish_snapshot(root, source, now=NOW)
    assert manifest["row_counts"]["main.jobs"] == 0
    pin = snapshots.pin_latest_generation(source)
    pin.close()
    with pytest.raises(snapshots.GenerationError, match="stale for evidence reads"):
        snapshots.pin_latest_generation(source, newer_than_database=True)


def _database(path: Path, *, cold: bool = False) -> None:
    con = engine_db.connect(path)
    migration = schema_migrations.migrations()[0]
    migration.module.bootstrap(con)
    con.execute(
        "INSERT INTO prices (ticker,date,open,high,low,close,volume,first_fetched_at) "
        "VALUES ('SPY','2026-10-01',1,1,1,1,1,'2026-10-01')"
    )
    if cold:
        con.execute(
            "INSERT INTO intraday_prices VALUES "
            "('SPY','2026-10-01 14:30:00','1m',1,2,1,2,10,'fixture','2026-10-01')"
        )
        con.execute(
            "INSERT INTO source_response_receipts VALUES "
            "(1,1,'fixture','fixture','fixture','{}',?,TIMESTAMP '2026-10-01 11:00:00',"
            "TIMESTAMP '2026-10-01 12:00:00',200,'application/json',3,?,"
            "from_base64('AAEC'),'internal',?)",
            ["a" * 64, "b" * 64, "c" * 64],
        )
        con.execute(
            "INSERT INTO bitemporal_facts VALUES "
            "(1,1,'SPY','SPY','fixture',TIMESTAMP '2020-01-01',NULL,"
            "TIMESTAMP '2026-10-01',TIMESTAMP '2026-10-01',1,'{}',?,"
            "'fixture','v1',?,NULL,?)",
            ["d" * 64, "c" * 64, "e" * 64],
        )
        con.execute(
            "INSERT INTO actions_fetch_log VALUES "
            "('DUP','2026-10-01',0,0,'empty','fixture','2026-10-01'),"
            "('DUP','2026-10-01',0,0,'empty','fixture','2026-10-01')"
        )
        con.execute("INSERT INTO jobs (id,state) VALUES (1, 'running')")
    catalog_hash = schema_migrations.catalog_sha256(con)
    assert catalog_hash == migration.module.EXPECTED_CATALOG_SHA256
    con.execute(
        "CREATE TABLE schema_migrations (migration_id INTEGER PRIMARY KEY, "
        "migration_sha256 VARCHAR, source_commit VARCHAR, applied_at TIMESTAMPTZ, "
        "pre_catalog_sha256 VARCHAR, post_catalog_sha256 VARCHAR, "
        "recovery_manifest_sha256 VARCHAR)"
    )
    con.execute(
        "INSERT INTO schema_migrations VALUES (0, ?, ?, now(), ?, ?, ?)",
        [migration.sha256, "a" * 40, catalog_hash, catalog_hash, "b" * 64],
    )
    con.close()


def _cohort(root: Path) -> None:
    relatives = set(backup_database.EVIDENCE_FILES)
    relatives.update(backup_database._operational_files("2026-10-01"))
    for relative in relatives:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"path": relative}) + "\n")


def _repo(tmp_path: Path, *, cold: bool = False) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    source = root / "store" / "market.duckdb"
    source.parent.mkdir(parents=True)
    _database(source, cold=cold)
    _cohort(root)
    return root, source


def _alternate_relation(con, factory, tmp_path):
    if factory == "from_df":
        return con.from_df(pd.DataFrame({"id": [1]}))
    if factory == "values":
        return con.values([1])
    path = tmp_path / "relation.csv"
    path.write_text("id\n1\n")
    return con.read_csv(str(path))


def test_publish_is_atomic_retains_latest_plus_one_and_records_manifest(tmp_path):
    root, source = _repo(tmp_path)
    manifests = [
        publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=index))
        for index in range(3)
    ]
    directory = source.parent / "snapshots"
    files = sorted(
        path for path in directory.glob("market-*.duckdb") if not path.is_symlink()
    )

    assert len(files) == 2
    latest = directory / snapshots.LATEST_NAME
    assert latest.is_symlink() and os.readlink(latest) == manifests[-1]["snapshot"]
    manifest = json.loads(latest.resolve().with_suffix(".json").read_text())
    assert manifest == manifests[-1]
    assert manifest["row_counts"]["main.prices"] == 1
    assert manifest["hot_database"]["size_bytes"] == latest.resolve().stat().st_size
    assert len(manifest["hot_database"]["sha256"]) == 64
    assert manifest["database_schema_id"] == 0
    con = duckdb.connect(str(latest.resolve()), read_only=True)
    assert con.execute("SELECT ticker FROM prices").fetchone() == ("SPY",)
    con.close()


def test_generation_also_satisfies_same_directory_schema_one_price_reader(tmp_path):
    root, source = _repo(tmp_path, cold=True)
    publish_snapshot.publish_snapshot(root, source, now=NOW)
    directory = (source.parent / "snapshots").resolve()
    opened = (directory / "market-latest.duckdb").resolve(strict=True)
    manifest = json.loads(opened.with_suffix(".json").read_text())

    assert opened.parent == directory
    assert manifest["snapshot"] == opened.name
    assert manifest.get("schema_version") == 1
    assert len(manifest.get("sha256", "")) == 64
    assert datetime(2026, 10, 1, 20, tzinfo=timezone.utc) <= datetime.fromisoformat(
        manifest["as_of"],
    ) <= datetime.now(timezone.utc)
    assert snapshots._hash_file(opened) == manifest["sha256"]
    assert manifest["sha256"] == manifest["hot_database"]["sha256"]
    with duckdb.connect(str(opened), read_only=True) as con:
        assert con.execute("SELECT ticker,date FROM prices ORDER BY date DESC LIMIT 1").fetchone() == (
            "SPY", datetime(2026, 10, 1).date(),
        )
    with snapshots.pin_latest_generation(source) as info:
        assert info.manifest_schema_version == 2
        assert info.path == opened
        assert info.parts


@pytest.mark.parametrize("patch", [
    {"schema_version": 2}, {"schema_version": True}, {"sha256": "a" * 64},
    {"sha256": None}, {"unexpected": 1},
])
def test_generation_refuses_inconsistent_compatibility_fields(tmp_path, patch):
    root, source = _repo(tmp_path)
    manifest = publish_snapshot.publish_snapshot(root, source, now=NOW)
    path = source.parent / "snapshots" / Path(manifest["snapshot"]).with_suffix(".json")
    body = dict(manifest)
    body.pop("manifest_sha256")
    body.update(patch)
    body["manifest_sha256"] = backup_database.canonical_sha256(body)
    path.write_text(json.dumps(body))

    with pytest.raises(snapshots.GenerationError, match="no valid published generation"):
        snapshots.pin_latest_generation(source)


@pytest.mark.parametrize("remove", [("schema_version",), ("sha256",), ("schema_version", "sha256")])
def test_generation_compatibility_pair_is_complete_or_absent_for_older_manifests(tmp_path, remove):
    root, source = _repo(tmp_path)
    manifest = publish_snapshot.publish_snapshot(root, source, now=NOW)
    path = source.parent / "snapshots" / Path(manifest["snapshot"]).with_suffix(".json")
    body = dict(manifest)
    body.pop("manifest_sha256")
    for field in remove:
        body.pop(field)
    body["manifest_sha256"] = backup_database.canonical_sha256(body)
    path.write_text(json.dumps(body))

    if len(remove) == 2:
        with snapshots.pin_latest_generation(source) as info:
            assert info.manifest_schema_version == 2
    else:
        with pytest.raises(snapshots.GenerationError, match="no valid published generation"):
            snapshots.pin_latest_generation(source)


@pytest.mark.parametrize("wal", [False, True])
def test_publish_never_uses_a_logical_whole_database_copy(tmp_path, monkeypatch, wal):
    root, source = _repo(tmp_path)
    if wal:
        source.with_name(f"{source.name}.wal").touch()
    monkeypatch.setattr(
        backup_database,
        "_copy_database",
        lambda *_args: (_ for _ in ()).throw(AssertionError("whole database copy used")),
    )

    manifest = publish_snapshot.publish_snapshot(root, source, now=NOW)

    assert manifest["row_counts"]["main.prices"] == 1


@pytest.mark.parametrize("factory", ["from_df", "values", "read_csv"])
def test_publish_refuses_catalog_drift_from_alternate_relation_factory(
    tmp_path, capsys, factory,
):
    root, source = _repo(tmp_path, cold=True)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    latest = source.parent / "snapshots" / snapshots.LATEST_NAME
    writer = engine_db.connect(source)
    try:
        _alternate_relation(writer, factory, tmp_path).create(f"bypass_{factory}")
    finally:
        writer.close()

    status = publish_snapshot.main([
        "--repo-root", str(root), "--source", str(source),
    ])

    output = json.loads(capsys.readouterr().out)
    assert status == 1
    assert output["status"] == "failed"
    assert "catalog changed outside" in output["reason"]
    assert os.readlink(latest) == first["snapshot"]


def test_publish_refuses_cold_truncate_through_alternate_relation_factory(tmp_path):
    root, source = _repo(tmp_path, cold=True)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    latest = source.parent / "snapshots" / snapshots.LATEST_NAME
    writer = engine_db.connect(source)
    try:
        writer.from_df(pd.DataFrame({"id": [1]})).query(
            "input_rows", "TRUNCATE TABLE bitemporal_facts",
        )
    finally:
        writer.close()

    with pytest.raises(
        publish_snapshot.SnapshotError,
        match="cardinality regressed below published frontier",
    ):
        publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))

    assert os.readlink(latest) == first["snapshot"]


def test_semantic_mismatch_discards_generation(tmp_path, monkeypatch):
    root, source = _repo(tmp_path)
    monkeypatch.setattr(
        publish_snapshot, "_verify_semantic_equality",
        lambda *_args: (_ for _ in ()).throw(
            publish_snapshot.SnapshotError("generation differs from source")
        ),
    )

    with pytest.raises(publish_snapshot.SnapshotError, match="differs from source"):
        publish_snapshot.publish_snapshot(root, source, now=NOW)

    directory = source.parent / "snapshots"
    assert not (directory / snapshots.LATEST_NAME).exists()
    assert not list(directory.glob("market-*.duckdb"))
    assert not list(directory.glob("market-*.json"))


def test_failed_publication_preserves_previous_latest(tmp_path, monkeypatch):
    root, source = _repo(tmp_path)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    latest = source.parent / "snapshots" / snapshots.LATEST_NAME

    monkeypatch.setattr(
        publish_snapshot,
        "_build_hot_database",
        lambda *_args: (_ for _ in ()).throw(OSError("hot build failed")),
    )
    with pytest.raises(publish_snapshot.SnapshotError, match="hot build failed"):
        publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))

    assert os.readlink(latest) == first["snapshot"]
    assert len([path for path in latest.parent.glob("market-*.duckdb") if not path.is_symlink()]) == 1


def test_min_age_skip_is_successful_and_logged(tmp_path, monkeypatch, capsys):
    root, source = _repo(tmp_path)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    monkeypatch.setattr(
        publish_snapshot,
        "_unique_destination",
        lambda *_args: (_ for _ in ()).throw(AssertionError("copy was not skipped")),
    )

    status = publish_snapshot.main([
        "--repo-root", str(root),
        "--source", str(source),
        "--min-age-minutes", "120",
    ])

    output = json.loads(capsys.readouterr().out)
    assert status == 0
    assert output["status"] == "skipped"
    assert output["snapshot"] == first["snapshot"]
    assert "minimum age is 120 minutes" in output["reason"]


def test_latest_snapshot_requires_publication_after_database_write(tmp_path):
    root, source = _repo(tmp_path)
    manifest = publish_snapshot.publish_snapshot(root, source, now=NOW)

    assert snapshots.latest_snapshot(source, newer_than_database=True) is not None
    future = datetime.fromisoformat(manifest["as_of"]) + timedelta(seconds=1)
    os.utime(source, ns=(int(future.timestamp() * 1e9),) * 2)

    assert snapshots.latest_snapshot(source) is not None
    assert snapshots.latest_snapshot(source, newer_than_database=True) is None


def _fake_snapshot(directory: Path, stamp: str, *, size: int = 8, manifest: bool = True,
                   recorded_size: int | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"market-{stamp}.duckdb"
    path.write_bytes(b"x" * size)
    if manifest:
        path.with_suffix(".json").write_text(json.dumps({
            "schema_version": 1,
            "snapshot": path.name,
            "source_database": "store/market.duckdb",
            "source_data_commit": None,
            "as_of": NOW.isoformat(),
            "size_bytes": size if recorded_size is None else recorded_size,
            "sha256": "0" * 64,
            "row_counts": {"main.prices": 1},
        }))
    return path


def _point_latest(directory: Path, snapshot: Path) -> None:
    os.symlink(snapshot.name, directory / snapshots.LATEST_NAME)


def test_retention_skips_unverified_copies_when_counting_previous(tmp_path):
    directory = tmp_path / "store" / "snapshots"
    verified = _fake_snapshot(directory, "20261001T000000000000Z")
    truncated = _fake_snapshot(directory, "20261002T000000000000Z", recorded_size=99)
    orphan = _fake_snapshot(directory, "20261003T000000000000Z", manifest=False)
    latest = _fake_snapshot(directory, "20261004T000000000000Z")
    _point_latest(directory, latest)

    publish_snapshot._retain_newest(directory)

    assert verified.exists() and latest.exists()
    assert not truncated.exists() and not truncated.with_suffix(".json").exists()
    assert not orphan.exists()
    assert os.readlink(directory / snapshots.LATEST_NAME) == latest.name


def test_retention_never_deletes_the_snapshot_market_latest_names(tmp_path):
    directory = tmp_path / "store" / "snapshots"
    oldest = _fake_snapshot(directory, "20261001T000000000000Z")
    previous = _fake_snapshot(directory, "20261002T000000000000Z")
    # market-latest names an unverified copy that is older than a newer file
    # (a publication in flight); both stay, with one verified previous copy.
    latest = _fake_snapshot(directory, "20261003T000000000000Z", recorded_size=1)
    in_flight = _fake_snapshot(directory, "20261004T000000000000Z", manifest=False)
    _point_latest(directory, latest)

    plan = snapshots.retention_plan(directory, keep_previous=1)

    assert plan.latest == latest
    assert plan.keep == (previous, latest, in_flight)
    assert plan.delete == (oldest,)
    publish_snapshot._retain_newest(directory, keep_previous=0)
    assert sorted(path.name for path in directory.glob("market-2*.duckdb")) == [
        latest.name, in_flight.name,
    ]


def test_retention_deletes_nothing_without_a_valid_latest(tmp_path):
    directory = tmp_path / "store" / "snapshots"
    first = _fake_snapshot(directory, "20261001T000000000000Z")
    second = _fake_snapshot(directory, "20261002T000000000000Z")
    third = _fake_snapshot(directory, "20261003T000000000000Z")

    publish_snapshot._retain_newest(directory)
    assert first.exists() and second.exists() and third.exists()

    os.symlink("../market.duckdb", directory / snapshots.LATEST_NAME)
    assert snapshots.retention_plan(directory).delete == ()


def test_retention_orders_same_microsecond_suffixes_after_the_base_name(tmp_path):
    directory = tmp_path / "store" / "snapshots"
    base = _fake_snapshot(directory, "20261001T000000000000Z")
    suffixed = _fake_snapshot(directory, "20261001T000000000000Z-1")
    newest = _fake_snapshot(directory, "20261001T000000000001Z")
    _point_latest(directory, newest)

    plan = snapshots.retention_plan(directory, keep_previous=1)

    assert plan.keep == (suffixed, newest) and plan.delete == (base,)


def test_retention_dry_run_lists_without_publishing_deleting_or_opening(
    tmp_path, monkeypatch, capsys,
):
    root = tmp_path / "repo"
    source = root / "store" / "market.duckdb"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"d" * 32)
    directory = source.parent / "snapshots"
    oldest = _fake_snapshot(directory, "20261001T000000000000Z", size=16)
    previous = _fake_snapshot(directory, "20261002T000000000000Z", size=16)
    latest = _fake_snapshot(directory, "20261003T000000000000Z", size=16)
    _point_latest(directory, latest)
    monkeypatch.setattr(
        publish_snapshot.duckdb, "connect",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("database opened")),
    )
    monkeypatch.setattr(
        publish_snapshot, "_unique_destination",
        lambda *_args: (_ for _ in ()).throw(AssertionError("publication attempted")),
    )

    status = publish_snapshot.main([
        "--repo-root", str(root), "--source", str(source), "--retention-dry-run",
    ])

    output = json.loads(capsys.readouterr().out)
    assert status == 0 and output["status"] == "dry-run"
    assert output["latest"] == latest.name
    assert [item["snapshot"] for item in output["keep"]] == [previous.name, latest.name]
    assert output["delete"] == [
        {"snapshot": oldest.name, "size_bytes": 16, "verified": True},
    ]
    assert output["snapshot_soft_cap_gb"] == publish_snapshot.resources.SNAPSHOT_SOFT_GB
    assert output["store_soft_cap_gb"] == publish_snapshot.resources.STORE_SOFT_GB
    assert {"snapshots_gb", "store_gb_excluding_snapshots"} <= output.keys()
    assert oldest.exists() and previous.exists()


def test_generation_freshness_detects_a_commit_in_held_writer_wal(tmp_path):
    root, source = _repo(tmp_path)
    published = publish_snapshot.publish_snapshot(root, source, now=NOW)
    primary_mtime = source.stat().st_mtime_ns
    writer = duckdb.connect(str(source))
    try:
        writer.execute("UPDATE prices SET volume=999 WHERE ticker='SPY'")
        wal = source.with_name(f"{source.name}.wal")
        assert wal.is_file()
        assert source.stat().st_mtime_ns == primary_mtime
        assert (
            snapshots.source_storage_identity(source)
            != published["source_storage_identity"]
        )
        with pytest.raises(snapshots.GenerationError, match="stale for evidence"):
            snapshots.pin_latest_generation(source, newer_than_database=True)
        assert snapshots.latest_snapshot(source, newer_than_database=True) is None
    finally:
        writer.close()


def test_wal_commit_prevents_stale_minimum_age_skip(tmp_path):
    root, source = _repo(tmp_path)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    writer = duckdb.connect(str(source))
    try:
        writer.execute("UPDATE prices SET volume=999 WHERE ticker='SPY'")
        with pytest.raises(publish_snapshot.SnapshotError, match="different configuration"):
            publish_snapshot.publish_snapshot(
                root, source, now=NOW + timedelta(seconds=1), min_age_minutes=120,
            )
    finally:
        writer.close()

    with snapshots.pin_latest_generation(source) as info:
        assert info.generation_id == first["generation_id"]


@pytest.mark.slow
def test_delta_generations_preserve_rows_share_parts_and_respect_reader_pins(tmp_path):
    root, source = _repo(tmp_path, cold=True)
    publish_snapshot.publish_snapshot(root, source, now=NOW)
    pin = snapshots.pin_latest_generation(source)
    first_info = pin.info
    assert first_info.manifest_schema_version == 2
    assert {record["table"] for record in first_info.parts} == {
        "main.intraday_prices", "main.bitemporal_facts", "main.source_response_receipts",
    }
    first_part_paths = {record["path"] for record in first_info.parts}
    with duckdb.connect(str(first_info.path), read_only=True) as con:
        assert con.execute("SELECT response_body FROM source_response_receipts").fetchone() == (
            b"\x00\x01\x02",
        )
        assert con.execute(
            "SELECT COUNT(*) FROM actions_fetch_log WHERE ticker='DUP'"
        ).fetchone() == (2,)

    writer = duckdb.connect(str(source))
    writer.execute(
        "INSERT INTO bitemporal_facts VALUES "
        "(2,1,'SPY','SPY','fixture',TIMESTAMP '2019-01-01',NULL,"
        "TIMESTAMP '2026-10-02',TIMESTAMP '2026-10-02',2,'{}',?,"
        "'fixture','v1',?, ?, ?)",
        ["f" * 64, "c" * 64, "e" * 64, "1" * 64],
    )
    writer.execute("UPDATE prices SET volume=NULL")
    writer.execute("DELETE FROM jobs WHERE id=1")
    writer.close()
    second = publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))
    third = publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=2))

    assert first_info.path.exists(), "a pinned old generation must survive retention"
    second_part_paths = {record["path"] for record in second["parts"]}
    assert first_part_paths & second_part_paths
    assert len({record["partition"] for record in second["parts"]
                if record["table"] == "main.bitemporal_facts"}) == 2
    assert second["metrics"]["cold_copy_operations"] == 1  # only the partition that grew
    assert second["metrics"]["cold_bytes_read"] > 0
    assert second["metrics"]["cold_bytes_serialized"] > 0
    assert third["metrics"]["cold_copy_operations"] == 0
    assert third["metrics"]["cold_frontier_reused_parts"] == 4
    assert third["metrics"]["cold_verification_rows"] == 4
    assert third["metrics"]["cold_verification_seconds"] >= 0
    assert all(record["key_min"] and record["key_max"] for record in third["parts"])
    latest = snapshots.pin_latest_generation(source)
    try:
        assert latest.info.generation_id == Path(third["snapshot"]).stem
        with duckdb.connect(str(latest.info.path), read_only=True) as con:
            assert con.execute(
                "SELECT event_at, revision FROM bitemporal_facts ORDER BY id"
            ).fetchall() == [
                (datetime(2020, 1, 1), 1),
                (datetime(2019, 1, 1), 2),
            ]
            assert con.execute("SELECT volume FROM prices").fetchone() == (None,)
            assert con.execute("SELECT COUNT(*) FROM jobs").fetchone() == (0,)
            assert con.execute(
                "SELECT COUNT(*) FROM actions_fetch_log WHERE ticker='DUP'"
            ).fetchone() == (2,)
    finally:
        latest.close()
    pin.close()
    publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=3))
    assert not first_info.path.exists()


_INTRADAY = ("INSERT INTO intraday_prices VALUES "
             "(?, TIMESTAMP '2026-10-02 13:30:00', '1m', 1, 2, 1, 2, 10, 'fixture', ?)")


def test_only_intraday_partitions_that_grew_are_exported_again(tmp_path):
    root, source = _repo(tmp_path, cold=True)
    with duckdb.connect(str(source)) as writer:
        writer.execute(_INTRADAY, ["QQQ", "2026-10-02"])
        writer.execute(_INTRADAY, ["OLD", None])
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    with duckdb.connect(str(source)) as writer:
        writer.execute(_INTRADAY, ["IWM", "2026-10-02"])  # a second pull on a published day
        writer.execute(_INTRADAY, ["IWM2", "2026-10-03"])
    second = publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))

    def parts(manifest):
        return {record["partition"]: record for record in manifest["parts"]
                if record["table"] == "main.intraday_prices"}

    before, after = parts(first), parts(second)
    assert sorted(after) == ["2026-10-01", "2026-10-02", "2026-10-03", "__null__"]
    assert {day for day in before if before[day] == after[day]} == {"2026-10-01", "__null__"}
    assert after["2026-10-02"]["row_count"] == 2
    assert second["metrics"]["cold_copy_operations"] == 2
    with snapshots.pin_latest_generation(source) as info:
        with duckdb.connect(str(info.path), read_only=True) as con:
            con.execute(f"ATTACH '{source}' AS original (READ_ONLY)")
            for left, right in (("", "original."), ("original.", "")):
                assert con.execute(
                    f"SELECT COUNT(*) FROM (SELECT * FROM {left}intraday_prices EXCEPT ALL "
                    f"SELECT * FROM {right}intraday_prices)").fetchone() == (0,)


def test_nothing_is_reused_when_the_published_view_does_not_read_the_recorded_parts(
    tmp_path, monkeypatch,
):
    root, source = _repo(tmp_path, cold=True)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    view_part_paths = publish_snapshot._view_part_paths
    monkeypatch.setattr(
        publish_snapshot, "_view_part_paths",
        lambda connection, spec, database: [
            *view_part_paths(connection, spec, database), "/elsewhere.parquet"],
    )
    second = publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))
    assert second["metrics"]["cold_frontier_reused_parts"] == 0
    assert second["metrics"]["cold_copy_operations"] == len(first["parts"]) == 3


@pytest.mark.parametrize("fault, refused", [
    (None, False), ("other-file", True), ("short-partition", True), ("changed-row", True),
])
def test_final_check_still_covers_reused_and_rebuilt_partitions(tmp_path, fault, refused):
    capture, hot = tmp_path / "capture.duckdb", tmp_path / "hot.duckdb"
    rows = {"2026-10-01": [("A", 1), ("B", 2)], "2026-10-02": [("A", 3), ("A", 3), ("B", None)],
            "2026-10-03": [("C", 5)]}
    written = {day: list(values) for day, values in rows.items()}
    if fault == "short-partition":  # the total still matches
        written["2026-10-01"].pop()
        written["2026-10-03"].append(("C", 5))
    if fault == "changed-row":
        written["2026-10-02"][0] = ("A", 4)
    parts = []
    with engine_db.connect(capture) as con, duckdb.connect() as writer:
        con.execute("CREATE TABLE t(ticker VARCHAR, volume BIGINT, as_of DATE)")
        for day, values in rows.items():
            con.executemany("INSERT INTO t VALUES (?, ?, ?)", [(*row, day) for row in values])
            writer.execute("CREATE OR REPLACE TABLE t(ticker VARCHAR, volume BIGINT, as_of DATE)")
            writer.executemany("INSERT INTO t VALUES (?, ?, ?)",
                               [(*row, day) for row in written[day]])
            writer.execute(f"COPY t TO '{tmp_path / day}.parquet' (FORMAT PARQUET)")
            parts.append({"table": "main.t", "path": f"{day}.parquet"})
    paths = ", ".join(f"'{tmp_path / record['path']}'" for record in parts)
    with engine_db.connect(hot) as con:
        con.execute(f"CREATE VIEW t AS SELECT * FROM read_parquet([{paths}])")
    if fault == "other-file":
        parts[0] = {**parts[0], "path": "recorded-elsewhere.parquet"}
    specs = {"main.t": {"schema": "main", "table": "t", "availability_column": "as_of"}}

    def check():
        return publish_snapshot._verify_semantic_equality(
            capture, hot, {"main.t": 6}, specs, parts,
            {"main.t": {"2026-10-01", "2026-10-03"}})

    if refused:
        with pytest.raises(publish_snapshot.SnapshotError, match="differs from source"):
            check()
    else:
        assert check()["rows"] == 6


@pytest.mark.parametrize("mutation", ["update", "delete-insert"])
def test_same_count_cold_correction_never_publishes_stale_parts(tmp_path, mutation):
    root, source = _repo(tmp_path, cold=True)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    writer = duckdb.connect(str(source))
    try:
        if mutation == "update":
            writer.execute(
                "UPDATE bitemporal_facts SET revision=9, "
                "normalized_payload='{\"corrected\":true}' WHERE id=1"
            )
        else:
            row = list(writer.execute(
                "SELECT * FROM bitemporal_facts WHERE id=1"
            ).fetchone())
            row[9] = 9
            row[10] = '{"corrected":true}'
            writer.execute("DELETE FROM bitemporal_facts WHERE id=1")
            writer.execute(
                "INSERT INTO bitemporal_facts VALUES " + "(" + ",".join("?" for _ in row) + ")",
                row,
            )
    finally:
        writer.close()

    with pytest.raises(
        publish_snapshot.SnapshotError,
        match="changed at or below published frontier",
    ):
        publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))

    with snapshots.pin_latest_generation(source) as info:
        assert info.generation_id == Path(first["snapshot"]).stem
        with duckdb.connect(str(info.path), read_only=True) as con:
            assert con.execute(
                "SELECT revision,normalized_payload FROM bitemporal_facts WHERE id=1"
            ).fetchone() == (1, "{}")


def test_non_frontier_cold_update_fails_closed(tmp_path):
    root, source = _repo(tmp_path, cold=True)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    writer = duckdb.connect(str(source))
    writer.execute("UPDATE intraday_prices SET volume=999 WHERE ticker='SPY'")
    writer.close()

    with pytest.raises(
        publish_snapshot.SnapshotError,
        match="changed at or below published frontier",
    ):
        publish_snapshot.publish_snapshot(
            root, source, now=NOW + timedelta(seconds=1),
        )

    with snapshots.pin_latest_generation(source) as info:
        assert info.generation_id == first["generation_id"]
        with duckdb.connect(str(info.path), read_only=True) as con:
            assert con.execute(
                "SELECT volume FROM intraday_prices WHERE ticker='SPY'"
            ).fetchone() == (10,)


@pytest.mark.parametrize(
    "statement", [
        "TRUNCATE TABLE bitemporal_facts",
        "DELETE FROM bitemporal_facts WHERE id=1",
    ],
)
def test_publication_refuses_cold_cardinality_regression_and_keeps_pointer(
    tmp_path, statement,
):
    root, source = _repo(tmp_path, cold=True)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    latest = source.parent / "snapshots" / snapshots.LATEST_NAME
    writer = duckdb.connect(str(source))
    writer.execute(statement)
    writer.close()

    with pytest.raises(
        publish_snapshot.SnapshotError,
        match="cardinality regressed below published frontier",
    ):
        publish_snapshot.publish_snapshot(
            root, source, now=NOW + timedelta(seconds=1),
        )

    assert os.readlink(latest) == first["snapshot"]
    with duckdb.connect(str(source), read_only=True) as primary:
        assert primary.execute(
            "SELECT COUNT(*) FROM bitemporal_facts"
        ).fetchone() == (0,)
    with snapshots.pin_latest_generation(source) as info:
        assert info.generation_id == first["generation_id"]
        with duckdb.connect(str(info.path), read_only=True) as con:
            assert con.execute("SELECT COUNT(*) FROM bitemporal_facts").fetchone() == (1,)


def test_generation_pin_refuses_a_corrupt_cold_part(tmp_path):
    root, source = _repo(tmp_path, cold=True)
    manifest = publish_snapshot.publish_snapshot(root, source, now=NOW)
    part = source.parent / "snapshots" / manifest["parts"][0]["path"]
    part.chmod(0o600)
    part.write_bytes(part.read_bytes() + b"corrupt")

    with pytest.raises(snapshots.GenerationError, match="no valid published generation"):
        snapshots.pin_latest_generation(source)


def test_eight_generation_readers_do_not_contend_with_primary_writer(tmp_path, monkeypatch):
    root, source = _repo(tmp_path, cold=True)
    publish_snapshot.publish_snapshot(root, source, now=NOW)
    writer = duckdb.connect(str(source))
    from server import db as server_db  # the API's read path pins generations
    monkeypatch.setattr(server_db, "DEFAULT_DB", source)
    assert server_db.refresh_generation()

    def read_generation(_index):
        with server_db.read_con() as con:
            return con.execute(
                "SELECT COUNT(*), MIN(event_at) FROM bitemporal_facts"
            ).fetchone()

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert list(pool.map(read_generation, range(8))) == [
                (1, datetime(2020, 1, 1))
            ] * 8
    finally:
        writer.close()


def test_failed_pointer_swap_keeps_prior_generation_and_prunes_new_parts(
    tmp_path, monkeypatch,
):
    root, source = _repo(tmp_path, cold=True)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    first_parts = {record["path"] for record in first["parts"]}
    con = duckdb.connect(str(source))
    con.execute(
        "INSERT INTO bitemporal_facts VALUES "
        "(2,1,'SPY','SPY','fixture',TIMESTAMP '2019-01-01',NULL,"
        "TIMESTAMP '2026-10-02',TIMESTAMP '2026-10-02',2,'{}',?,"
        "'fixture','v1',?, ?, ?)",
        ["f" * 64, "c" * 64, "e" * 64, "1" * 64],
    )
    con.close()
    monkeypatch.setattr(
        publish_snapshot,
        "_swap_latest",
        lambda *_args: (_ for _ in ()).throw(OSError("pointer swap failed")),
    )

    with pytest.raises(publish_snapshot.SnapshotError, match="pointer swap failed"):
        publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))

    info = snapshots.latest_snapshot(source)
    assert info is not None and info.generation_id == Path(first["snapshot"]).stem
    remaining_parts = {
        path.relative_to(source.parent / "snapshots").as_posix()
        for path in (source.parent / "snapshots" / "parts").rglob("*.parquet")
    }
    assert remaining_parts == first_parts


def _kill_snapshot_at(root, source, boundary, signum):
    # This runs in an exec child. Patch only the scratch volume's capacity and
    # deliver the signal after the real filesystem operation has returned.
    import shutil
    from unittest.mock import patch

    directory = source.parent / "snapshots"
    replace, symlink, unlink = os.replace, os.symlink, Path.unlink
    qualified = publish_snapshot._qualified
    latest = directory / snapshots.LATEST_NAME

    def reached(step):
        if step == boundary:
            os.kill(os.getpid(), signum)

    def after_replace(src, dst):
        replace(src, dst)
        dst = Path(dst)
        if dst == latest:
            reached("latest")
        elif dst.parent == directory and snapshots.SNAPSHOT_PATTERN.fullmatch(dst.name):
            reached("hot")
        elif dst.parent == directory and dst.suffix == ".json" and dst.name.startswith("market-"):
            reached("manifest")
        elif dst.suffix == ".parquet":
            reached("part")
        elif "blobs" in dst.parts:
            reached("blob")
        elif dst.name == publish_snapshot.STORAGE_SIGNATURES_FILE:
            reached("signatures")

    def after_symlink(target, name, **kwargs):
        symlink(target, name, **kwargs)
        reached("staged-link")

    def during_hot_build(*args, **kwargs):
        if boundary == "hot-wal" and any(directory.glob(".market-*.tmp.wal")):
            reached("hot-wal")
        return qualified(*args, **kwargs)

    def after_unlink(path, *args, **kwargs):
        result = unlink(path, *args, **kwargs)
        if path.parent == directory and snapshots.SNAPSHOT_PATTERN.fullmatch(path.name):
            reached("retire-hot")
        return result

    with (
        patch.dict(publish_snapshot.store_limits.require_free_space.__kwdefaults__,
                   disk_usage=lambda _: shutil._ntuple_diskusage(1024**4, 0, 1024**4)),
        patch.object(os, "replace", after_replace),
        patch.object(os, "symlink", after_symlink),
        patch.object(Path, "unlink", after_unlink),
        patch.object(publish_snapshot, "_qualified", during_hot_build),
    ):
        signal.signal(signal.SIGTERM, publish_snapshot._terminate)
        publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=2))
    raise AssertionError(f"publication did not reach {boundary}")


@pytest.mark.slow
@pytest.mark.parametrize(("boundary", "signum"), [
    ("part", signal.SIGKILL), ("hot-wal", signal.SIGKILL),
    ("blob", signal.SIGKILL), ("hot", signal.SIGKILL),
    ("manifest", signal.SIGKILL), ("staged-link", signal.SIGKILL),
    ("latest", signal.SIGTERM), ("latest", signal.SIGKILL),
    ("signatures", signal.SIGKILL), ("retire-hot", signal.SIGKILL),
])
def test_restart_at_snapshot_commit_boundaries(tmp_path, boundary, signum):
    root, source = _repo(tmp_path)
    directory = source.parent / "snapshots"
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    if boundary == "retire-hot":
        publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))
    previous = os.readlink(directory / snapshots.LATEST_NAME)
    with duckdb.connect(str(source)) as writer:
        writer.execute("INSERT INTO jobs (id, state) VALUES (7, 'done')")
        writer.execute(
            "INSERT INTO bitemporal_facts VALUES "
            "(1,1,'TEST','TEST','fixture',TIMESTAMP '2020-01-01',NULL,"
            "TIMESTAMP '2020-02-01',TIMESTAMP '2020-02-01',1,'{}',?,"
            "'fixture','v1',?,NULL,?)", ["d" * 64, "c" * 64, "e" * 64],
        )
    (root / backup_database.EVIDENCE_FILES[0]).write_text('{"fixture":2}\n')

    child = subprocess.run([sys.executable, "-c", (
        "from pathlib import Path; import sys; "
        "from tests.test_publish_snapshot import _kill_snapshot_at; "
        "_kill_snapshot_at(Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3],int(sys.argv[4]))"
    ), str(root), str(source), boundary, str(int(signum))], timeout=120)
    assert child.returncode == (128 + signum if signum == signal.SIGTERM else -signum)

    with snapshots.pin_latest_generation(source) as info:
        crashed_latest = info.path.name
        committed = crashed_latest != previous
        with duckdb.connect(str(info.path), read_only=True) as reader:
            assert reader.execute("SELECT id FROM jobs").fetchall() == ([(7,)] if committed else [])
    if signum == signal.SIGKILL:
        assert committed == (boundary in {"latest", "signatures", "retire-hot"})
    # The next timer tick may correctly skip publication. Its predecessor no
    # longer owns a capture or a temporary WAL, regardless of that decision.
    assert publish_snapshot.publish_snapshot(root, source, if_changed=True, now=NOW)["status"] == "skipped"
    assert not list(directory.glob(".capture-*"))
    assert not list(directory.glob(".market-*.tmp.wal"))
    recovered = publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=3))
    with snapshots.pin_latest_generation(source, newer_than_database=True) as info:
        assert info.path.name == recovered["snapshot"]
        with duckdb.connect(str(info.path), read_only=True) as reader:
            assert reader.execute("SELECT id FROM jobs").fetchall() == [(7,)]
            assert reader.execute("SELECT id FROM bitemporal_facts").fetchall() == [(1,)]
    assert sorted(p.name for p in directory.glob("market-*.json")) == sorted(
        Path(name).with_suffix(".json").name for name in [crashed_latest, recovered["snapshot"]]
    )
    assert not list(directory.glob(".*.tmp"))
    if boundary == "retire-hot":
        assert not (directory / Path(first["snapshot"]).with_suffix(".json")).exists()


@pytest.mark.slow
def test_rolled_back_generation_does_not_take_its_predecessors_slot(tmp_path, monkeypatch):
    root, source = _repo(tmp_path)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    directory = source.parent / "snapshots"
    predecessor = directory / first["snapshot"]
    original_pin = snapshots.pin_latest_generation
    held = []

    def fail_after_reader_pins(*args, **kwargs):
        pin = original_pin(*args, **kwargs)
        if pin.info.path != predecessor:
            held.append(pin)
            raise snapshots.GenerationError("post-switch verification unavailable")
        return pin

    try:
        with monkeypatch.context() as patch:
            patch.setattr(publish_snapshot, "pin_latest_generation", fail_after_reader_pins)
            with pytest.raises(publish_snapshot.SnapshotError, match="post-switch"):
                publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))
        with original_pin(source) as info:
            assert info.path == predecessor
        rejected = held[0].info.path
        publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=2))
        assert predecessor.exists() and rejected.exists()
    finally:
        for pin in held:
            pin.close()
    publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=3))
    assert not rejected.exists()


def test_reader_refuses_generation_from_newer_database_schema(tmp_path):
    root, source = _repo(tmp_path)
    manifest = publish_snapshot.publish_snapshot(root, source, now=NOW)
    manifest_path = source.parent / "snapshots" / Path(manifest["snapshot"]).with_suffix(".json")
    payload = json.loads(manifest_path.read_text())
    payload.pop("manifest_sha256")
    payload["database_schema_id"] = 2
    payload["manifest_sha256"] = backup_database.canonical_sha256(payload)
    manifest_path.write_text(json.dumps(payload))

    assert snapshots.latest_snapshot(source) is None


@pytest.mark.parametrize(
    ("column", "value", "message"),
    [
        ("migration_sha256", "f" * 64, "hash does not match source"),
        ("source_commit", "not-a-git-commit", "source commit is invalid"),
    ],
)
def test_publisher_uses_exact_shared_schema_verifier(
    tmp_path, column, value, message,
):
    root, source = _repo(tmp_path)
    con = duckdb.connect(str(source))
    con.execute(f"UPDATE schema_migrations SET {column}=?", [value])
    con.close()

    with pytest.raises(publish_snapshot.SnapshotError, match=message):
        publish_snapshot.publish_snapshot(root, source, now=NOW)


def test_corrupt_recent_generation_is_republished_not_throttled(tmp_path):
    root, source = _repo(tmp_path, cold=True)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    part = source.parent / "snapshots" / first["parts"][0]["path"]
    content = bytearray(part.read_bytes())
    content[len(content) // 2] ^= 1
    part.chmod(0o600)
    part.write_bytes(content)

    replacement = publish_snapshot.publish_snapshot(
        root, source, now=NOW + timedelta(seconds=1), min_age_minutes=120,
    )

    assert replacement.get("status") != "skipped"
    with snapshots.pin_latest_generation(source) as info:
        assert info.generation_id == Path(replacement["snapshot"]).stem


def test_publication_and_failure_pruning_are_serialized(tmp_path, monkeypatch):
    root, source = _repo(tmp_path, cold=True)
    reached_manifest = threading.Event()
    release_manifest = threading.Event()
    second_started = threading.Event()
    original_write = publish_snapshot._write_manifest
    original_build = publish_snapshot._build_hot_database

    def paused_write(path, manifest):
        if threading.current_thread().name == "publisher-a":
            reached_manifest.set()
            assert release_manifest.wait(10)
        return original_write(path, manifest)

    def failing_second(*args, **kwargs):
        if threading.current_thread().name == "publisher-b":
            raise OSError("second publisher failed")
        return original_build(*args, **kwargs)

    monkeypatch.setattr(publish_snapshot, "_write_manifest", paused_write)
    monkeypatch.setattr(publish_snapshot, "_build_hot_database", failing_second)
    results = {}

    def run_a():
        results["a"] = publish_snapshot.publish_snapshot(root, source, now=NOW)

    def run_b():
        second_started.set()
        try:
            publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))
        except publish_snapshot.SnapshotError as exc:
            results["b"] = str(exc)

    first_thread = threading.Thread(target=run_a, name="publisher-a")
    second_thread = threading.Thread(target=run_b, name="publisher-b")
    first_thread.start()
    assert reached_manifest.wait(10)
    second_thread.start()
    assert second_started.wait(10)
    second_thread.join(0.1)
    assert second_thread.is_alive(), "second publisher did not wait for publication lock"
    release_manifest.set()
    first_thread.join(20)
    second_thread.join(20)

    assert results["b"] == "second publisher failed"
    with snapshots.pin_latest_generation(source) as info:
        assert info.generation_id == Path(results["a"]["snapshot"]).stem


def test_new_payload_directory_chain_is_synced_before_pointer(tmp_path, monkeypatch):
    root, source = _repo(tmp_path, cold=True)
    synced = []
    original_sync = publish_snapshot._sync_directory

    def recording_sync(path):
        snapshots_root = source.parent / "snapshots"
        synced.append(
            path.relative_to(snapshots_root).as_posix()
            if path.is_relative_to(snapshots_root)
            else "parent"
        )
        original_sync(path)

    monkeypatch.setattr(publish_snapshot, "_sync_directory", recording_sync)
    publish_snapshot.publish_snapshot(root, source, now=NOW)

    assert "parts" in synced
    assert "parts/intraday_prices" in synced
    assert "blobs" in synced
    assert any(value.startswith("blobs/") for value in synced)
    assert synced[-1] == "."


@pytest.mark.parametrize("failure", ["part-directory", "blob-prefix"])
def test_directory_fsync_failure_never_advances_pointer(tmp_path, monkeypatch, failure):
    root, source = _repo(tmp_path, cold=failure == "part-directory")
    original_sync = publish_snapshot._sync_directory

    def failing_sync(path):
        snapshots_root = source.parent / "snapshots"
        relative = (
            path.relative_to(snapshots_root)
            if path.is_relative_to(snapshots_root)
            else Path("parent")
        )
        is_part = failure == "part-directory" and path.name == "intraday_prices"
        is_blob = (
            failure == "blob-prefix"
            and len(relative.parts) == 2
            and relative.parts[0] == "blobs"
        )
        if is_part or is_blob:
            raise OSError(f"{failure} fsync failed")
        original_sync(path)

    monkeypatch.setattr(publish_snapshot, "_sync_directory", failing_sync)

    with pytest.raises(publish_snapshot.SnapshotError, match="fsync failed"):
        publish_snapshot.publish_snapshot(root, source, now=NOW)
    assert not (source.parent / "snapshots" / snapshots.LATEST_NAME).exists()


@pytest.mark.slow
def test_metadata_resolver_holds_generation_pin_for_direct_snapshot_reader(tmp_path):
    root, source = _repo(tmp_path, cold=True)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    resolved = snapshots.latest_snapshot(source)
    assert resolved is not None and resolved._lifetime_pin is not None

    publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))
    publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=2))
    first_path = source.parent / "snapshots" / first["snapshot"]
    assert first_path.exists()

    resolved._lifetime_pin.close()
    publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=3))
    assert not first_path.exists()


def test_crash_orphan_never_displaces_a_valid_rollback_generation(tmp_path):
    directory = tmp_path / "snapshots"
    directory.mkdir()
    valid = []
    for offset in range(2):
        path = directory / f"market-20261002T12000{offset}000000Z.duckdb"
        path.write_bytes(f"valid-{offset}".encode())
        manifest = {
            "schema_version": 1,
            "snapshot": path.name,
            "source_database": "store/market.duckdb",
            "source_data_commit": None,
            "as_of": (NOW + timedelta(seconds=offset)).isoformat(),
            "size_bytes": path.stat().st_size,
            "sha256": publish_snapshot._sha256(path),
            "row_counts": {},
        }
        path.with_suffix(".json").write_text(json.dumps(manifest))
        valid.append(path)
    second_path = valid[-1]
    orphan = directory / "market-20261002T120001500000Z.duckdb"
    orphan.write_bytes(b"crash orphan")

    current = directory / "market-20261002T120002000000Z.duckdb"
    current.write_bytes(b"current")
    current.with_suffix(".json").write_text(json.dumps({
        "schema_version": 1,
        "snapshot": current.name,
        "source_database": "store/market.duckdb",
        "source_data_commit": None,
        "as_of": (NOW + timedelta(seconds=2)).isoformat(),
        "size_bytes": current.stat().st_size,
        "sha256": publish_snapshot._sha256(current),
        "row_counts": {},
    }))
    # Retention deletes nothing without a valid market-latest, so name the current file.
    os.symlink(current.name, directory / snapshots.LATEST_NAME)
    publish_snapshot._retain_newest(directory)

    assert second_path.exists()
    assert not orphan.exists()
    assert len([
        path for path in directory.glob("market-*.duckdb") if not path.is_symlink()
    ]) == 2


def test_invariant_checker_resolves_and_reads_a_published_generation(tmp_path):
    from tools import check_invariants

    root, source = _repo(tmp_path, cold=True)
    published = publish_snapshot.publish_snapshot(root, source, now=NOW)

    latest = check_invariants.resolve_snapshot("latest", root)
    explicit = check_invariants.resolve_snapshot(str(latest.path), root)
    assert latest.name == Path(published["snapshot"]).name
    assert latest.sha256 == explicit.sha256 == published["hot_database"]["sha256"]
    assert latest.as_of == explicit.as_of
    result = check_invariants.run(latest, root, [], names=["ohlc_geometry"])
    assert result["invariants"]["ohlc_geometry"]["facts"]["bars"] == 1


def test_duckdb_fingerprint_is_order_type_and_value_sensitive_and_session_stable():
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE t (k INTEGER, v DOUBLE, s VARCHAR, b BLOB, ts TIMESTAMPTZ, l INTEGER[])"
    )
    con.execute(
        "INSERT INTO t VALUES (1, 0.1, 'a', '\\xAB'::BLOB, '2026-01-01 00:00:00+00', [1]), "
        "(2, NULL, 'b''c', NULL, NULL, NULL)"
    )
    base = snapshots.query_fingerprint(con, "SELECT * FROM t", order_by=("k",), key_columns=("k",))
    assert base[1] == 2 and base[3] == [["int", 1]] and base[4] == [["int", 2]]
    assert snapshots.query_fingerprint(
        con, "SELECT * FROM t", order_by=("k",), key_columns=("k",)
    ) == base
    con.execute("SET TimeZone='Asia/Singapore'")
    assert snapshots.query_fingerprint(con, "SELECT * FROM t", order_by=("k",))[0] == base[0]
    reversed_order = snapshots.query_fingerprint(con, "SELECT -k AS k, v, s, b, ts, l FROM t",
                                                 order_by=("k",))
    assert reversed_order[0] != base[0]
    con.execute("CREATE TABLE wide AS SELECT k::BIGINT AS k, v, s, b, ts, l FROM t")
    assert snapshots.query_fingerprint(con, "SELECT * FROM wide", order_by=("k",))[0] != base[0]
    con.execute("UPDATE t SET v = 0.1000000000000001 WHERE k = 1")
    assert snapshots.query_fingerprint(con, "SELECT * FROM t", order_by=("k",))[0] != base[0]
    con.execute("UPDATE t SET v = 0.1, s = NULL WHERE k = 1")
    assert snapshots.query_fingerprint(con, "SELECT * FROM t", order_by=("k",))[0] != base[0]
    assert con.execute("SELECT current_setting('memory_limit')").fetchone()[0] != "4.0 GiB"


def test_publication_keeps_writers_out_for_the_whole_capture(tmp_path, monkeypatch):
    """Review round 2: closing a descriptor on the primary released the handle's fcntl lock."""
    root, source = _repo(tmp_path)
    writer = (
        "import duckdb, sys\n"
        "try:\n"
        "    c = duckdb.connect(sys.argv[1])\n"
        "    c.execute(\"INSERT INTO jobs (id,state) VALUES (77, 'done')\")\n"
        "    c.close()\n"
        "    print('writer committed')\n"
        "except duckdb.Error as exc:\n"
        "    print('writer refused:', type(exc).__name__)\n"
    )
    attempts = []
    original = publish_snapshot.source_storage_identity

    def identity_with_a_writer_from_another_process(path):
        result = subprocess.run([sys.executable, "-c", writer, str(source)],
                                capture_output=True, text=True, check=True)
        attempts.append(result.stdout.strip())
        return original(path)

    monkeypatch.setattr(
        publish_snapshot, "source_storage_identity", identity_with_a_writer_from_another_process,
    )

    manifest = publish_snapshot.publish_snapshot(root, source, now=NOW)

    assert attempts and all(attempt.startswith("writer refused") for attempt in attempts)
    con = duckdb.connect(str(source), read_only=True)
    try:
        assert manifest["row_counts"]["main.jobs"] == con.execute(
            "SELECT COUNT(*) FROM jobs").fetchone()[0]
    finally:
        con.close()
    assert manifest["source_storage_identity"] == original(source)
    assert not list(source.parent.glob("snapshots/.capture-*"))


def test_publication_refuses_a_primary_that_changed_during_its_capture(tmp_path, monkeypatch):
    root, source = _repo(tmp_path)
    original = publish_snapshot._copy_in_child

    def copy_then_touch(path, destination):
        result = original(path, destination)
        os.utime(source, ns=(1, 1))  # the primary's identity moves under the capture
        return result

    monkeypatch.setattr(publish_snapshot, "_copy_in_child", copy_then_touch)

    with pytest.raises(publish_snapshot.SnapshotError, match="changed while it was being captured"):
        publish_snapshot.publish_snapshot(root, source, now=NOW)

def _market_hours_after(moment: datetime, hours: float = 4) -> datetime:
    """A weekday 11:00 New York at least ``hours`` after ``moment`` (generations record
    the wall clock, and publish-on-change publishes only in weekday market hours)."""
    from zoneinfo import ZoneInfo

    new_york = ZoneInfo("America/New_York")
    day = (moment + timedelta(hours=hours)).astimezone(new_york).date()
    while True:
        candidate = datetime(day.year, day.month, day.day, 11, tzinfo=new_york)
        if candidate.weekday() < 5 and candidate >= moment + timedelta(hours=hours):
            return candidate.astimezone(timezone.utc)
        day += timedelta(days=1)


def _later() -> datetime:
    return _market_hours_after(datetime.now(timezone.utc))


def test_publish_on_change_skips_unchanged_busy_and_running_publications(tmp_path):
    import fcntl

    root, source = _repo(tmp_path)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    directory = source.parent / "snapshots"

    unchanged = publish_snapshot.publish_snapshot(root, source, if_changed=True, now=_later())
    assert unchanged["status"] == "skipped" and unchanged["snapshot"] == first["snapshot"]

    writer = duckdb.connect(str(source))
    writer.execute("INSERT INTO jobs (id,state) VALUES (5, 'done')")
    writer.close()
    with open(root / ".nightly.lock", "a") as producer:  # a producer is running
        fcntl.flock(producer.fileno(), fcntl.LOCK_EX)
        busy = publish_snapshot.publish_snapshot(root, source, if_changed=True, now=_later())
    assert busy["status"] == "skipped" and "producer active" in busy["reason"]
    with open(directory / ".generation-publish.lock", "a") as running:
        fcntl.flock(running.fileno(), fcntl.LOCK_EX)
        concurrent = publish_snapshot.publish_snapshot(root, source, if_changed=True, now=_later())
    assert concurrent == {"status": "skipped", "reason": "another publication is running"}

    changed = publish_snapshot.publish_snapshot(root, source, if_changed=True, now=_later())
    assert changed["generation_id"] != first["generation_id"]
    assert changed["row_counts"]["main.jobs"] == 1


def test_publish_on_change_backs_off_after_failure_and_recovers(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    source = root / "store/market.duckdb"
    source.parent.mkdir(parents=True)
    source.touch()
    monkeypatch.setattr(publish_snapshot, "_unchanged_generation", lambda *_args: None)
    attempts = []

    def fail(*_args, **_kwargs):
        attempts.append(1)
        raise publish_snapshot.SnapshotError("failure after capture")

    monkeypatch.setattr(publish_snapshot, "_publish_locked", fail)
    with pytest.raises(publish_snapshot.SnapshotError, match="failure after capture"):
        publish_snapshot.publish_snapshot(root, source, if_changed=True, now=NOW)
    skipped = publish_snapshot.publish_snapshot(
        root, source, if_changed=True, now=NOW + timedelta(minutes=30),
    )
    assert skipped["status"] == "skipped" and "backoff" in skipped["reason"]
    assert len(attempts) == 1
    monkeypatch.setattr(publish_snapshot, "_publish_locked", lambda *_args, **_kwargs: {"ok": 1})
    assert publish_snapshot.publish_snapshot(
        root, source, if_changed=True, now=NOW + timedelta(hours=1),
    ) == {"ok": 1}
    # A successful later publication clears failure state.
    assert publish_snapshot.publish_snapshot(
        root, source, if_changed=True, now=NOW + timedelta(hours=1, minutes=1),
    ) == {"ok": 1}


def test_publish_on_change_detects_killed_attempt_before_recapturing(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    source = root / "store/market.duckdb"
    source.parent.mkdir(parents=True)
    source.touch()
    child = r'''
import os, signal, sys
from datetime import datetime
from pathlib import Path
from tools import publish_snapshot as pub
pub._unchanged_generation = lambda *_args: None
def killed(*_args, **_kwargs):
    os.kill(os.getpid(), signal.SIGKILL)
pub._publish_locked = killed
pub.publish_snapshot(Path(sys.argv[1]), Path(sys.argv[2]), if_changed=True,
                     now=datetime.fromisoformat(sys.argv[3]))
'''
    process = subprocess.run([sys.executable, "-c", child, str(root), str(source),
                              NOW.isoformat()], timeout=20)
    assert process.returncode == -9
    state = source.parent / "snapshots" / publish_snapshot.PUBLISH_ON_CHANGE_ATTEMPT_FILE
    assert json.loads(state.read_text())["failed_at"] is None
    monkeypatch.setattr(publish_snapshot, "_unchanged_generation", lambda *_args: None)
    calls = []
    monkeypatch.setattr(publish_snapshot, "_publish_locked",
                        lambda *_args, **_kwargs: calls.append(1) or {"ok": 1})
    for minutes in (30, 60, 89):
        result = publish_snapshot.publish_snapshot(
            root, source, if_changed=True, now=NOW + timedelta(minutes=minutes),
        )
        assert result["status"] == "skipped" and "backoff" in result["reason"]
    assert not calls
    assert publish_snapshot.publish_snapshot(
        root, source, if_changed=True, now=NOW + timedelta(minutes=90),
    ) == {"ok": 1}
    assert not state.exists()


def test_publish_on_change_contention_is_a_skip_without_failure_backoff(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    source = root / "store/market.duckdb"
    source.parent.mkdir(parents=True)
    source.touch()
    monkeypatch.setattr(publish_snapshot, "_unchanged_generation", lambda *_args: None)
    monkeypatch.setattr(publish_snapshot, "_publish_locked", lambda *_args, **_kwargs:
                        (_ for _ in ()).throw(publish_snapshot.PublicationBusy("producer active")))
    result = publish_snapshot.publish_snapshot(root, source, if_changed=True, now=NOW)
    assert result == {"status": "skipped", "reason": "producer active"}
    assert not (source.parent / "snapshots" / publish_snapshot.PUBLISH_ON_CHANGE_ATTEMPT_FILE).exists()


@pytest.mark.parametrize("contents", ["{broken", '{"started_at":"2026-10-02T12:00:00", "failed_at":null}',
                                      '{"started_at":"2026-10-02T12:00:00+02:00", "failed_at":null}'])
def test_invalid_change_backoff_expires_and_warns(tmp_path, monkeypatch, caplog, contents):
    root, source = _repo(tmp_path)
    directory = source.parent / "snapshots"
    directory.mkdir()
    marker = directory / publish_snapshot.PUBLISH_ON_CHANGE_ATTEMPT_FILE
    marker.write_text(contents)
    monkeypatch.setattr(publish_snapshot, "_unchanged_generation", lambda *_args: None)

    def publish(*_args, **_kwargs):
        # The corrupt marker was replaced by the current valid attempt.
        assert json.loads(marker.read_text())["failed_at"] is None
        return {"ok": 1}

    monkeypatch.setattr(publish_snapshot, "_publish_locked", publish)
    assert publish_snapshot.publish_snapshot(root, source, if_changed=True, now=NOW) == {"ok": 1}
    assert not marker.exists()
    assert "invalid publication attempt" in caplog.text.lower()


def test_inherited_capture_lock_keeps_queued_writer_out_until_capture(tmp_path, monkeypatch):
    import fcntl
    import selectors

    root, source = _repo(tmp_path)
    copy_capture = publish_snapshot._copy_capture
    build = publish_snapshot._build_hot_database
    waiter_code = r'''
import fcntl, sys
with open(sys.argv[1], 'a') as guard:
    print('WAITING', flush=True)
    fcntl.flock(guard, fcntl.LOCK_EX)
    print('ACQUIRED', flush=True)
'''
    events = []
    with (root / ".nightly.lock").open("a") as inherited:
        fcntl.flock(inherited, fcntl.LOCK_EX)
        waiter = subprocess.Popen([sys.executable, "-c", waiter_code,
                                   str(root / ".nightly.lock")], stdout=subprocess.PIPE, text=True)
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(waiter.stdout, selectors.EVENT_READ)
                assert ready.select(15)
                assert waiter.stdout.readline().strip() == "WAITING"

            def captured(*args):
                assert waiter.poll() is None
                with (root / ".nightly.lock").open("a") as probe:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = copy_capture(*args)
                events.append("captured")
                return result

            def build_after_handoff(*args):
                output, _ = waiter.communicate(timeout=15)
                assert output.strip() == "ACQUIRED" and waiter.returncode == 0
                assert events == ["captured"]
                events.append("writer")
                build(*args)

            monkeypatch.setattr(publish_snapshot, "_copy_capture", captured)
            monkeypatch.setattr(publish_snapshot, "_build_hot_database", build_after_handoff)
            result = publish_snapshot.publish_snapshot(
                root, source, held_locks=frozenset({".nightly.lock"}),
                release_lock_fd=inherited.fileno(),
            )
            assert result["row_counts"]["main.prices"] == 1
            assert events == ["captured", "writer"]
        finally:
            fcntl.flock(inherited, fcntl.LOCK_UN)
            if waiter.poll() is None:
                waiter.kill()
            waiter.communicate(timeout=15)


def test_real_producer_lock_error_is_publication_busy(tmp_path):
    import fcntl

    root, source = _repo(tmp_path)
    with (root / ".nightly.lock").open("a") as producer:
        fcntl.flock(producer, fcntl.LOCK_EX)
        with pytest.raises(publish_snapshot.PublicationBusy, match="active process holds"):
            publish_snapshot.publish_snapshot(root, source)
        skipped = publish_snapshot.publish_snapshot(root, source, if_changed=True, now=NOW)
        assert skipped["status"] == "skipped" and "producer active" in skipped["reason"]


def test_real_duckdb_writer_lock_error_is_publication_busy(tmp_path, monkeypatch):
    import selectors

    root, source = _repo(tmp_path)
    child = '''import duckdb, sys
with duckdb.connect(sys.argv[1]) as writer:
    print('READY', flush=True)
    sys.stdin.read(1)
'''
    writer = subprocess.Popen([sys.executable, "-c", child, str(source)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(writer.stdout, selectors.EVENT_READ)
            assert ready.select(15)
            assert writer.stdout.readline().strip() == "READY"
        monkeypatch.setattr(publish_snapshot, "CAPTURE_LOCK_WAIT_S", 0.0)
        with pytest.raises(publish_snapshot.PublicationBusy, match="producer active"):
            publish_snapshot.publish_snapshot(root, source)
        skipped = publish_snapshot.publish_snapshot(root, source, if_changed=True, now=NOW)
        assert skipped["status"] == "skipped" and "producer active" in skipped["reason"]
        assert not (source.parent / "snapshots" / publish_snapshot.PUBLISH_ON_CHANGE_ATTEMPT_FILE).exists()
    finally:
        writer.communicate("x", timeout=15)


@pytest.mark.parametrize("failure", ["missing", "capture", "skip", "early_error", "retention"])
def test_inherited_lock_is_released_on_every_early_exit(tmp_path, monkeypatch, failure):
    import fcntl

    root, source = _repo(tmp_path)
    with (root / ".nightly.lock").open("a") as inherited:
        fcntl.flock(inherited, fcntl.LOCK_EX)
        kwargs = {"held_locks": frozenset({".nightly.lock"}),
                  "release_lock_fd": inherited.fileno()}
        if failure == "missing":
            with pytest.raises(FileNotFoundError):
                publish_snapshot.publish_snapshot(root, source.with_name("missing.duckdb"), **kwargs)
        elif failure == "capture":
            monkeypatch.setattr(publish_snapshot, "_copy_capture", lambda *_args:
                                (_ for _ in ()).throw(publish_snapshot.SnapshotError("capture failure")))
            with pytest.raises(publish_snapshot.SnapshotError, match="capture failure"):
                publish_snapshot.publish_snapshot(root, source, **kwargs)
        elif failure == "skip":
            monkeypatch.setattr(publish_snapshot, "_unchanged_generation",
                                lambda *_args: {"status": "skipped"})
            assert publish_snapshot.publish_snapshot(root, source, if_changed=True, **kwargs)["status"] == "skipped"
        else:
            if failure == "early_error":
                monkeypatch.setattr(publish_snapshot.signal, "signal", lambda *_args:
                                    (_ for _ in ()).throw(RuntimeError("before capture")))
            else:
                monkeypatch.setattr(publish_snapshot, "retention_listing", lambda *_args: {})
            args = ["--repo-root", str(root), "--source", str(source), "--held-lock", ".nightly.lock",
                    "--release-lock-fd", str(inherited.fileno())]
            if failure == "early_error":
                with pytest.raises(RuntimeError, match="before capture"):
                    publish_snapshot.main(args)
            else:
                assert publish_snapshot.main([*args, "--retention-dry-run"]) == 0
        with (root / ".nightly.lock").open("a") as queued:
            fcntl.flock(queued, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("failure", [RuntimeError("Query interrupted"),
                                      duckdb.Error("Could not set lock after capture")])
def test_publish_on_change_failure_after_capture_preserves_previous_and_backs_off(
    tmp_path, monkeypatch, failure,
):
    root, source = _repo(tmp_path)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    monkeypatch.setattr(publish_snapshot, "_unchanged_generation", lambda *_args: None)

    def interrupted(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(publish_snapshot, "_verify_append_only_prefix", interrupted)
    with pytest.raises((RuntimeError, publish_snapshot.SnapshotError)):
        publish_snapshot.publish_snapshot(root, source, if_changed=True, now=NOW)
    assert os.readlink(source.parent / "snapshots" / snapshots.LATEST_NAME) == first["snapshot"]
    assert not list((source.parent / "snapshots").glob(".capture-*"))
    retry = publish_snapshot.publish_snapshot(
        root, source, if_changed=True, now=NOW + timedelta(minutes=30),
    )
    assert retry["status"] == "skipped" and "backoff" in retry["reason"]


def test_publish_on_change_publishes_in_market_hours_at_most_every_three_hours(tmp_path):
    root, source = _repo(tmp_path)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    writer = duckdb.connect(str(source))
    writer.execute("INSERT INTO jobs (id,state) VALUES (5, 'done')")
    writer.close()
    open_ = _market_hours_after(datetime.fromisoformat(first["as_of"]), hours=3)  # 11:00 NY

    def publish(at):
        return publish_snapshot.publish_snapshot(root, source, if_changed=True, now=at)

    saturday = open_ + timedelta(days=5 - open_.weekday())
    for outside in (open_ - timedelta(hours=4), open_ + timedelta(hours=9), saturday):
        skipped = publish(outside)          # 07:00 and 20:00 New York, and a Saturday
        assert skipped["status"] == "skipped" and "market hours" in skipped["reason"]
    due = publish(open_)
    assert due["generation_id"] != first["generation_id"]
    writer = duckdb.connect(str(source))
    writer.execute("INSERT INTO jobs (id,state) VALUES (6, 'done')")
    writer.close()
    soon = publish(datetime.fromisoformat(due["as_of"]) + timedelta(hours=2))
    assert soon["status"] == "skipped"
    assert "every three hours" in soon["reason"] or "market hours" in soon["reason"]


@pytest.mark.parametrize("mode", ["changed", "unchanged", "min-age", "max-age-pin"])
def test_clock_rollback_never_certifies_a_future_capture(tmp_path, monkeypatch, mode):
    root, source = _repo(tmp_path)

    class Clock(datetime):
        # A Wednesday during market hours in both readings.
        value = datetime(2026, 12, 30, 17, tzinfo=timezone.utc)

        @classmethod
        def now(cls, _tz):
            return cls.value

    monkeypatch.setattr(publish_snapshot, "datetime", Clock)
    first = publish_snapshot.publish_snapshot(root, source)
    Clock.value -= timedelta(hours=1)
    if mode == "max-age-pin":
        monkeypatch.setattr(snapshots, "datetime", Clock)
        with pytest.raises(snapshots.GenerationError, match="freshness"):
            with snapshots.pin_latest_generation(source, max_age=timedelta(hours=24)):
                pass
        return
    if mode == "changed":
        with duckdb.connect(str(source)) as writer:
            writer.execute("INSERT INTO jobs (id,state) VALUES (7, 'done')")
    result = publish_snapshot.publish_snapshot(
        root, source, if_changed=mode != "min-age", min_age_minutes=120 if mode == "min-age" else None,
    )
    assert result.get("generation_id") and result["generation_id"] != first["generation_id"], result
    assert datetime.fromisoformat(result["as_of"]) == Clock.value
    with snapshots.pin_latest_generation(source, newer_than_database=True) as info:
        with duckdb.connect(str(info.path), read_only=True) as reader:
            assert reader.execute("SELECT id FROM jobs").fetchall() == ([(7,)] if mode == "changed" else [])


def test_clock_rollback_bounds_persisted_failure_backoff(tmp_path):
    backoff = publish_snapshot.PUBLISH_ON_CHANGE_FAILURE_BACKOFF
    future = NOW + timedelta(days=2)
    publish_snapshot._write_change_attempt(tmp_path, future.isoformat(), future.isoformat())
    retry = publish_snapshot._change_failure_backoff(tmp_path, NOW)
    assert retry and (NOW + backoff).isoformat() in retry["reason"]
    assert publish_snapshot._change_failure_backoff(tmp_path, NOW + backoff) is None


def test_publish_on_change_skips_a_change_confined_to_tables_no_reader_uses(tmp_path):
    root, source = _repo(tmp_path)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    later = _market_hours_after(datetime.fromisoformat(first["as_of"]))
    unread = "pit_import_batches"
    assert f"main.{unread}" in publish_snapshot.UNREAD_TABLES
    writer = duckdb.connect(str(source))
    writer.execute(
        f"INSERT INTO {unread} VALUES ('b', 1, 'd', 'v', '1', 'l', TIMESTAMP '2026-10-01', "
        "false, '{}', 'f', 0, TIMESTAMP '2026-10-01')")
    writer.close()

    skipped = publish_snapshot.publish_snapshot(root, source, if_changed=True, now=later)
    assert skipped["status"] == "skipped"
    assert skipped["reason"] == f"only tables no reader uses changed: main.{unread}"

    writer = duckdb.connect(str(source))
    writer.execute("INSERT INTO jobs (id,state) VALUES (9, 'done')")
    writer.close()
    published = publish_snapshot.publish_snapshot(root, source, if_changed=True, now=later)
    assert published["generation_id"] != first["generation_id"]
    recorded = json.loads(
        (source.parent / "snapshots" / publish_snapshot.STORAGE_SIGNATURES_FILE).read_text())
    assert recorded["generation_id"] == published["generation_id"]
    assert set(recorded["signatures"]) == set(published["row_counts"])


def test_storage_signatures_change_only_for_the_written_table(tmp_path):
    path = tmp_path / "store.duckdb"
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE a AS SELECT range AS id FROM range(200000)")
    con.execute("CREATE TABLE b AS SELECT range AS id FROM range(200000)")
    con.close()

    def signatures():
        reader = duckdb.connect(str(path), read_only=True)
        try:
            return publish_snapshot.storage_signatures(reader)
        finally:
            reader.close()

    before = signatures()
    writer = duckdb.connect(str(path))
    writer.execute("UPDATE a SET id = id + 1000000 WHERE id = 7")
    writer.close()
    after_update = signatures()
    assert after_update["main.a"] != before["main.a"]
    assert after_update["main.b"] == before["main.b"]
    # A write still in the WAL shows too.
    subprocess.run([sys.executable, "-c", (
        "import duckdb, os, sys; c = duckdb.connect(sys.argv[1]); "
        "c.execute(\"SET checkpoint_threshold='1TB'\"); "
        "c.execute('INSERT INTO b VALUES (-1)'); os._exit(0)"), str(path)], check=True)
    assert path.with_name("store.duckdb.wal").exists()
    pending = signatures()
    assert pending["main.b"] != after_update["main.b"]
    assert pending["main.a"] == after_update["main.a"]


def test_unread_tables_are_named_by_no_code_the_api_imports():
    import re
    from collections import defaultdict

    from tools import affected_tests

    graph = affected_tests.Graph()
    imports = defaultdict(set)
    for dependency, importers in graph.importers.items():
        for importer in importers:
            imports[importer].add(dependency)
    closure, pending = set(), ["server/main.py"]
    while pending:
        path = pending.pop()
        if path not in closure:
            closure.add(path)
            pending.extend(imports.get(path, ()))
    text = "\n".join((graph.root / path).read_text() for path in closure if path.endswith(".py"))
    assert len(closure) > 100
    for qualified in publish_snapshot.UNREAD_TABLES:
        assert not re.search(rf"\b{re.escape(qualified.split('.', 1)[1])}\b", text), qualified


def test_publish_on_change_skips_while_a_writer_has_the_primary_open(tmp_path):

    root, source = _repo(tmp_path)
    publish_snapshot.publish_snapshot(root, source, now=NOW)
    ready_file, release_file = tmp_path / "writer.ready", tmp_path / "writer.release"
    writer = subprocess.Popen(
        [sys.executable, "-c",
         "import pathlib, sys, time, duckdb\n"
         "src, rdy, rel = map(pathlib.Path, sys.argv[1:4])\n"
         "con = duckdb.connect(str(src))\n"
         "con.execute(\"INSERT INTO jobs (id,state) VALUES (6, 'done')\")\n"
         "rdy.write_text(\"1\")\n"
         "deadline = time.monotonic() + 30\n"
         "while not rel.exists() and time.monotonic() < deadline:\n"
         "    time.sleep(0.02)\n"
         "con.close()",
         str(source), str(ready_file), str(release_file)],
    )
    try:
        deadline = time.monotonic() + 30
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_file.exists()
        result = publish_snapshot.publish_snapshot(root, source, if_changed=True, now=_later())
    finally:
        release_file.write_text("1")
        writer.wait(timeout=30)
    assert result["status"] == "skipped" and "producer active" in result["reason"]


@pytest.mark.parametrize(("printed", "kib"), [
    ("1.2 PiB", int(1.2 * 1024**5) // 1024), ("3.7 GiB", int(3.7 * 1024**3) // 1024),
    ("4.0 GB", 4 * 1000**3 // 1024), ("2048 bytes", 2),
])
def test_memory_limit_text_is_restored_in_a_unit_duckdb_parses(printed, kib):
    assert snapshots.memory_limit_setting(printed) == f"{kib}KiB"
    con = duckdb.connect()
    try:
        con.execute(f"SET memory_limit='{snapshots.memory_limit_setting(printed)}'")
    finally:
        con.close()


def test_generation_manifest_records_the_duckdb_version(tmp_path):
    root, source = _repo(tmp_path)
    manifest = publish_snapshot.publish_snapshot(root, source, now=NOW)
    assert manifest["duckdb_version"] == duckdb.__version__
    assert snapshots.latest_snapshot(source).duckdb_version == duckdb.__version__


def test_publication_waits_out_a_short_writer_before_capturing(tmp_path):
    root, source = _repo(tmp_path)
    ready_file = tmp_path / "short_writer.ready"
    writer = subprocess.Popen(
        [sys.executable, "-c",
         "import pathlib, sys, time, duckdb; "
         "src, rdy = map(pathlib.Path, sys.argv[1:3]); "
         "con = duckdb.connect(str(src)); "
         "con.execute(\"INSERT INTO jobs (id,state) VALUES (8, 'done')\"); "
         "rdy.write_text(\"1\"); "
         "time.sleep(2); "
         "con.close()",
         str(source), str(ready_file)],
    )
    try:
        deadline = time.monotonic() + 30
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_file.exists()
        manifest = publish_snapshot.publish_snapshot(root, source, now=NOW)
    finally:
        writer.wait(timeout=30)
    assert manifest["row_counts"]["main.jobs"] == 1


def _publication_killed_mid_capture(root, source, signum):
    """Start a publication in a child process and send ``signum`` once its capture exists."""
    import signal as _signal

    directory = source.parent / "snapshots"
    child = subprocess.Popen(
        [sys.executable, "-c",
         # An exec child does not inherit pytest's scratch-volume fixture. Give its
         # temporary store the same deterministic capacity; reserve tests use low values.
         "import shutil; from engine.lib import store_limits; "
         "from tools import publish_snapshot; "
         "store_limits.require_free_space.__kwdefaults__['disk_usage'] = "
         "lambda _: shutil._ntuple_diskusage(1024**4, 0, 1024**4); "
         "raise SystemExit(publish_snapshot.main())",
         "--repo-root", str(root), "--source", str(source)],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,   # no pipes left open
    )
    deadline = time.monotonic() + 120
    sent = False
    while time.monotonic() < deadline and child.poll() is None:
        if directory.exists() and any(p.name.startswith(".capture-") for p in directory.iterdir()):
            child.send_signal(signum)
            sent = True
            break
        time.sleep(0.002)
    child.wait(120)
    assert sent, "the publication finished before its capture was seen"
    assert _signal.Signals(signum)
    return child.returncode, sorted(
        p.name for p in directory.iterdir()
        if p.name.startswith(".capture-") or (p.name.startswith(".") and p.name.endswith(".tmp"))
    )


def test_a_terminated_publication_removes_its_capture(tmp_path):
    import signal as _signal

    root, source = _repo(tmp_path, cold=True)
    returncode, leftovers = _publication_killed_mid_capture(root, source, _signal.SIGTERM)

    assert returncode != 0
    assert leftovers == []


def test_the_next_publication_reclaims_what_a_killed_one_left(tmp_path):
    import signal as _signal

    root, source = _repo(tmp_path, cold=True)
    returncode, leftovers = _publication_killed_mid_capture(root, source, _signal.SIGKILL)
    assert returncode == -_signal.SIGKILL
    assert any(name.startswith(".capture-") for name in leftovers)   # SIGKILL skips cleanup

    manifest = publish_snapshot.publish_snapshot(root, source, now=NOW)

    directory = source.parent / "snapshots"
    assert manifest["generation_id"]
    assert not [p for p in directory.iterdir()
                if p.name.startswith(".capture-") or p.name.endswith(".tmp")]


def test_publication_sweeps_stale_scratch_files_in_subdirectories_too(tmp_path):
    root, source = _repo(tmp_path, cold=True)
    first = publish_snapshot.publish_snapshot(root, source, now=NOW)
    directory = source.parent / "snapshots"
    stale = [
        directory / ".capture-market-x.0123.duckdb",
        directory / ".capture-market-x.0123.duckdb.wal",
        directory / ".market-x.duckdb.abcd.tmp",
        directory / ".parts" / ".prices.abcd.parquet.tmp",
        directory / "blobs" / "ab" / ".abcdef.1234.tmp",
        directory / publish_snapshot.SPILL_DIRECTORY / "duckdb_temp_storage-0.tmp",
    ]
    for path in stale:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"left by a killed publication")
    kept = sorted(p for p in directory.rglob("*") if p.is_file() and p not in stale)

    second = publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))

    assert second["generation_id"] != first["generation_id"]
    assert not [path for path in stale if path.exists()]
    survivors = {p for p in directory.rglob("*") if p.is_file()}
    # Retention may drop the oldest generation; nothing a published generation needs is gone.
    assert (directory / second["snapshot"]).exists() and all(
        (directory / record["path"]).exists() for record in second["parts"])
    assert any(p in survivors for p in kept)


def test_blocking_publication_wait_is_bounded(tmp_path):
    import fcntl

    lock = tmp_path / ".generation-publish.lock"
    with lock.open("a+b") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        started = time.monotonic()
        with pytest.raises(publish_snapshot.PublicationBusy, match="after waiting"):
            with publish_snapshot._publication_window(tmp_path, wait_seconds=0.3):
                pytest.fail("acquired a held publication lock")
        assert 0.25 <= time.monotonic() - started < 5
    with publish_snapshot._publication_window(tmp_path, wait_seconds=0.3):
        pass


def test_blocking_publication_wait_acquires_when_holder_releases(tmp_path):
    import fcntl

    lock = tmp_path / ".generation-publish.lock"
    holder = lock.open("a+b")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
    threading.Timer(0.2, holder.close).start()
    with publish_snapshot._publication_window(tmp_path, wait_seconds=10):
        pass


def test_releasing_a_closed_inherited_descriptor_is_not_an_error(tmp_path, monkeypatch):
    import errno

    descriptor = os.open(tmp_path / "held.lock", os.O_CREAT | os.O_RDWR, 0o600)
    os.close(descriptor)
    publish_snapshot._unlock_inherited(descriptor)  # EBADF: nothing is held

    def broken(fd, op):
        raise OSError(errno.EIO, "io error")

    monkeypatch.setattr(publish_snapshot.fcntl, "flock", broken)
    with pytest.raises(OSError):
        publish_snapshot._unlock_inherited(0)



def test_sliced_append_only_verifier_matches_exact_semantics(tmp_path, monkeypatch):
    """Partitioned/sliced cold append-only verification accepts appends and rejects edits."""
    monkeypatch.setattr(publish_snapshot, "_APPEND_VERIFY_SLICE_THRESHOLD", 0)
    root, source = _repo(tmp_path, cold=True)
    publish_snapshot.publish_snapshot(root, source, now=NOW)
    # Append new intraday row -> must succeed through sliced unkeyed + keyed paths
    with duckdb.connect(str(source)) as writer:
        writer.execute(
            "INSERT INTO intraday_prices(ticker, ts, interval, open, high, low, close, volume, source, as_of) "
            "VALUES ('QQQ', TIMESTAMP '2026-10-03 13:30:00', '1m', 100, 101, 99, 100.5, 20, 'yfinance', DATE '2026-10-03')"
        )
    publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=1))
    # Mutate existing unkeyed cold row -> must fail closed
    with duckdb.connect(str(source)) as writer:
        writer.execute("UPDATE intraday_prices SET volume=999 WHERE ticker='SPY'")
    with pytest.raises(
        publish_snapshot.SnapshotError,
        match="changed at or below published frontier",
    ):
        publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=2))
    # Restore intraday row and mutate keyed cold row at or below frontier -> must fail closed
    with duckdb.connect(str(source)) as writer:
        writer.execute("UPDATE intraday_prices SET volume=10 WHERE ticker='SPY'")
        writer.execute("UPDATE bitemporal_facts SET revision=99 WHERE id=1")
    with pytest.raises(
        publish_snapshot.SnapshotError,
        match="changed at or below published frontier",
    ):
        publish_snapshot.publish_snapshot(root, source, now=NOW + timedelta(seconds=3))
