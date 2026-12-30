"""Retrospective filing-clock proxies, not verified announcement times."""
import json
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from engine.free_earnings_timing import filing_timing


def test_recorded_clock_cannot_turn_late_bulk_availability_into_release_time():
    # Scalar clocks from 0000703351-17-000032 in the recorded SEC acceptance audit.
    args = dict(earnings_date=date(2017, 11, 1), form="8-K", items="2.02,9.01",
                label="2017-11-01T11:10:45.000Z")
    proxy = filing_timing(**args, sgml="20171101071045")
    assert (proxy.timing, proxy.confidence) == ("before_open", "filing_proxy_low")
    assert proxy.available_at == datetime(2017, 11, 1, 11, 10, 45, tzinfo=timezone.utc)
    bulk = filing_timing(**args)
    assert (bulk.timing, bulk.reason) == ("unknown", "no_verified_acceptance")
    assert bulk.available_at == datetime(2017, 11, 1, 15, 10, 45, tzinfo=timezone.utc)
    receipt = datetime(2017, 11, 1, 11, 12, tzinfo=timezone.utc)
    capped = filing_timing(**args, received_at=receipt)
    assert capped.available_at == receipt and capped.timing == "unknown"


@pytest.mark.parametrize(("clock", "expected"), [
    ("092959", "before_open"), ("093000", "regular_session"), ("125959", "regular_session"),
    ("130000", "after_close"), ("200000", "after_close"),
])
def test_half_day_exchange_boundaries(clock, expected):
    result = filing_timing(earnings_date=date(2024, 11, 29), form="8-K", items="9.01, 2.02",
                           sgml="20241129" + clock)
    assert result.timing == expected and result.confidence == "filing_proxy_low"


@pytest.mark.parametrize(("form", "items", "day", "clock", "reason"), [
    ("8-K/A", "2.02", 29, "20241129080000", "amendment"),
    ("10-Q", "2.02", 29, "20241129080000", "not_item_202"),
    ("8-K", "12.02", 29, "20241129080000", "not_item_202"),
    ("8-K", "2.02", 27, "20241129080000", "date_mismatch"),
    ("8-K", "2.02", 28, "20241128080000", "not_exchange_session"),
    ("8-K", "2.02", 29, None, "no_verified_acceptance"),
])
def test_no_timing_instead_of_inferring_original_announcement(form, items, day, clock, reason):
    result = filing_timing(earnings_date=date(2024, 11, day), form=form, items=items, sgml=clock)
    assert (result.timing, result.confidence, result.reason) == ("unknown", "unavailable", reason)


def test_contradictory_receipt_is_unusable():
    result = filing_timing(earnings_date=date(2024, 11, 29), form="8-K", items="2.02",
                           sgml="20241129130000",
                           received_at=datetime(2024, 11, 29, 17, 59, tzinfo=timezone.utc))
    assert result.timing == "unknown" and result.available_at is None


@pytest.mark.parametrize(("day", "clock", "expected"), [
    (date(2004, 6, 7), "20040607093100", "before_open"),
    (date(2005, 6, 1), "20050601155700", "after_close"),
])
def test_historical_special_open_and_close(day, clock, expected):
    result = filing_timing(earnings_date=day, form="8-K", items="2.02", sgml=clock)
    assert result.timing == expected


@pytest.mark.slow
def test_index_checked_filing_sessions_not_release_labels():
    source = Path(__file__).parent / "fixtures" / "sec_acceptance_audit.json"
    rows = [r for r in json.loads(source.read_text())["rows"]
            if r["sample"] == "item_202" and r["sgml_acceptance"][:8] <= "20250805"]
    counts = Counter()
    for r in rows:
        # Use the index's local date only to check the filing clock, never as an earnings date.
        day = datetime.fromisoformat(r["index_accepted"]).date()
        counts[filing_timing(earnings_date=day, form=r["form"], items=r["items"],
                             sgml=r["sgml_acceptance"]).timing] += 1
    assert counts == {"before_open": 9, "regular_session": 6, "after_close": 15}
