"""Restore the existing synthetic publisher fixture for a positive read-only smoke."""
from pathlib import Path
from tempfile import TemporaryDirectory

from engine.lib.snapshots import pin_latest_generation
from tests.test_publish_snapshot import _repo
from tools import backup_database, publish_snapshot


def restored_sample(directory: Path) -> str:
    """Return the published generation ID; refuse any existing work directory."""
    directory.mkdir(mode=0o700)
    recovered = directory / "recovered"
    primary = recovered / "store" / "market.duckdb"
    with TemporaryDirectory(dir=directory) as temp:
        root, original = _repo(Path(temp), cold=True)
        publish_snapshot.publish_snapshot(root, original)
        with pin_latest_generation(original) as info:
            backup_database._copy_generation_cohort(info, directory)
            (directory / "evidence").rename(recovered)
            primary.parent.mkdir(exist_ok=True)
            backup_database._restore_generation(info, primary)
    # The source generation (including its cold parts) no longer exists.
    return publish_snapshot.publish_snapshot(recovered, primary)["generation_id"]
