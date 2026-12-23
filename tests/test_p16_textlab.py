"""Reduced W4 text-lab contracts without torch or real SEC requests."""
from datetime import datetime
from zoneinfo import ZoneInfo

from farm.textlab.corpus import (
    build_corpus_inventory,
    first_open_strictly_after,
    label_clock,
)


def test_acceptance_enters_first_open_strictly_after_and_uses_early_close():
    preopen = datetime(2024, 11, 29, 8, tzinfo=ZoneInfo("America/New_York"))
    at_open = preopen.replace(hour=9, minute=30)
    assert first_open_strictly_after(preopen).isoformat() == "2024-11-29T14:30:00+00:00"
    assert first_open_strictly_after(at_open).isoformat() == "2024-12-02T14:30:00+00:00"
    assert label_clock(datetime(2024, 11, 29).date(), 1).isoformat() == (
        "2024-11-29T18:15:00+00:00"
    )


def test_inventory_keeps_full_year_grid_before_labels_and_deduplicates_accession():
    rows = [{
        "form": "8-K",
        "items": "2.02,9.01",
        "accession": "a1",
        "cik": "1",
        "accepted_at": "2015-01-02T13:00:00Z",
        "language": "en",
        "content_sha256": "a" * 64,
    }]
    inventory = build_corpus_inventory([*rows, *rows, {**rows[0], "items": "1.01"}])
    assert len(inventory["records"]) == 1
    assert inventory["year_counts"]["2015"] == 1
    assert set(inventory["year_counts"]) == {str(year) for year in range(2015, 2026)}


def test_inventory_parses_edgar_clock_and_buckets_year_in_new_york():
    rows = [{
        "form": "8-K", "items": "2.02", "accession": "year-edge", "cik": "2",
        "accepted_at": "2015-01-01T00:30:00Z", "language": "en",
        "content_sha256": "b" * 64,
    }]
    inventory = build_corpus_inventory(rows)
    assert inventory["records"] == []
    assert inventory["year_counts"]["2015"] == 0
