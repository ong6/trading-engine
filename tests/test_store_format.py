"""Physical format at the primary, snapshot and recovery boundaries."""
from contextlib import closing

import duckdb

from engine.lib import db
from engine.lib.snapshots import pin_latest_generation, verified_snapshot_file
from tests.test_backup_database import _source_database
from tests.test_publish_snapshot import NOW, _cohort, _database, _repo
from tools import backup_database, publish_snapshot


def _format(path):
    with path.open("rb") as f:
        header = f.read(20)
    assert header[8:12] == b"DUCK"
    return int.from_bytes(header[12:20], "little")


def _legacy(path):
    duckdb.connect(str(path), config={"storage_compatibility_version": "v1.0.0"}).close()


def test_primary_creation_and_legacy_reopen(tmp_path):
    for existing in (True, False):
        path = tmp_path / f"market-{existing}.duckdb"
        if existing:
            _legacy(path)
        with closing(db.connect(path)) as writer:
            writer.execute("CREATE TABLE payloads AS SELECT from_hex('00ff') AS body")
            with closing(duckdb.connect(str(path))) as reader:
                assert reader.execute("SELECT body FROM payloads").fetchone() == (b"\x00\xff",)
        assert _format(path) == (64 if existing else 68)
        with closing(db.connect(path, read_only=True)) as reader:
            assert reader.execute("SELECT body FROM payloads").fetchone() == (b"\x00\xff",)


def test_old_primary_new_hot_snapshot_preserves_rows(tmp_path):
    source = tmp_path / "store" / "market.duckdb"
    source.parent.mkdir()
    _legacy(source)
    _database(source, cold=True)
    _cohort(tmp_path)
    result = publish_snapshot.publish_snapshot(tmp_path, source, now=NOW)
    hot = source.parent / "snapshots" / result["snapshot"]
    assert (_format(source), _format(hot)) == (64, 68)
    with closing(duckdb.connect(str(hot), read_only=True)) as reader:
        assert reader.execute("SELECT response_body FROM source_response_receipts").fetchone() == (
            bytes(range(3)),)


def test_logical_bundle_and_reverse_attach_copy(tmp_path):
    source, compact, old_copy = (tmp_path / f"{name}.db" for name in ("old", "new", "back"))
    _legacy(source)
    _source_database(source)
    expected = backup_database._copy_database(source, compact)
    assert (_format(source), _format(compact)) == (64, 68)
    _legacy(old_copy)
    assert backup_database._copy_database(compact, old_copy) == expected
    assert _format(old_copy) == 64


def test_materialize_old_hot_generation_in_new_file(tmp_path, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(publish_snapshot, "DUCKDB_STORAGE_VERSION", "v1.0.0")
        root, source = _repo(tmp_path, cold=True)
        publish_snapshot.publish_snapshot(root, source, now=NOW)
    target = tmp_path / "bundle" / "market.duckdb"
    target.parent.mkdir()
    with pin_latest_generation(source) as info:
        assert _format(info.path) == 64
        assert backup_database._restore_generation(info, target) == info.source_snapshot
    assert _format(target) == 68


def test_generation_restores_after_its_folder_moves(tmp_path):
    root, source = _repo(tmp_path, cold=True)
    publish_snapshot.publish_snapshot(root, source, now=NOW)
    moved = tmp_path / "elsewhere"
    (source.parent / "snapshots").rename(moved)
    hot = next(moved.glob("market-2*.duckdb"))
    info = verified_snapshot_file(hot)
    assert info.cold_tables
    target = tmp_path / "bundle" / "market.duckdb"
    target.parent.mkdir()
    assert backup_database._restore_generation(info, target) == info.source_snapshot
