"""Offline replay of date receipts into a new, private price-audit input."""
import hashlib
import json
from datetime import date, datetime, timezone

import pytest

from engine.free_sources import FreeSourceError
from engine.lib import db
from tools.free_price_archive import stage_archive

DAY = date(2024, 10, 2)
CAPTURED = datetime(2024, 10, 3, 7, tzinfo=timezone.utc)


def _cache(cache, *, repeats=False):
    epoch = int(datetime(2024, 10, 2, 14, tzinfo=timezone.utc).timestamp() * 1000)
    def bar(i):
        return {"T": f"S{i}", "t": epoch, "o": 1, "l": 1, "h": 2, "c": 2, "v": 1.5}
    rows = [bar(i) for i in range(40)]
    if repeats:
        rows = [dict(bar(0), o=-1), *rows, bar(1)]
    body = json.dumps({"status": "OK", "adjusted": True, "resultsCount": len(rows),
                       "results": rows}).encode()
    digest = hashlib.sha256(body).hexdigest()
    d = cache / "massive" / DAY.isoformat()
    d.mkdir(parents=True)
    raw = d / f"{digest}.json"
    raw.write_bytes(body)
    (d / "receipt.json").write_text(json.dumps({"date": DAY.isoformat(),
        "fetched_at": CAPTURED.isoformat(), "source_sha256": digest, "raw_file": raw.name}))
    return raw


def test_stages_receipt_times_fractional_volume_and_both_orders_of_duplicates(tmp_path):
    raw = _cache(tmp_path / "in", repeats=True)
    out = tmp_path / "staged"
    stage_archive(tmp_path / "in", out, observed_by=CAPTURED)
    with db.connect(":memory:") as con:
        assert con.execute("SELECT * FROM read_parquet(?)", [str(out / "receipts.parquet")]
                           ).fetchone() == (DAY, CAPTURED, raw.stem, 40, 2)
        assert con.execute("SELECT count(*),min(volume) FROM read_parquet(?)",
                           [str(out / "bars.parquet")]).fetchone() == (40, 1.5)
        assert con.execute("SELECT ticker,reason FROM read_parquet(?) ORDER BY ALL",
                           [str(out / "rejects.parquet")]).fetchall() == [
            ("S0", "duplicate_ticker"), ("S0", "number"), ("S1", "duplicate_ticker"),
        ]
    with pytest.raises(FileExistsError):
        stage_archive(tmp_path / "in", out, observed_by=CAPTURED)


@pytest.mark.parametrize("fault", ["no_receipt", "changed_body", "future_receipt", "bad_date"])
def test_incomplete_evidence_does_not_publish_partial_files(tmp_path, fault):
    raw = _cache(tmp_path / "in")
    cutoff = CAPTURED
    if fault == "no_receipt":
        (raw.parent / "receipt.json").unlink()
    elif fault == "changed_body":
        raw.write_bytes(raw.read_bytes() + b" ")
    elif fault == "future_receipt":
        cutoff = datetime(2024, 10, 2, tzinfo=timezone.utc)
    else:
        raw.parent.rename(raw.parent.parent / "2024-10-42")
    with pytest.raises((FreeSourceError, ValueError)):
        stage_archive(tmp_path / "in", tmp_path / "out", observed_by=cutoff)
    assert not (tmp_path / "out").exists()
