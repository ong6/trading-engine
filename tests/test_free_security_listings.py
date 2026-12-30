"""A directory observation is not an uninterrupted listing or an issuer identifier."""
import hashlib
import io
import zipfile
from datetime import date, datetime, timezone

import pytest

from engine import free_security_listings as listings

HEADER = ("Nasdaq Traded|Symbol|Security Name|Listing Exchange|Market Category|ETF|"
          "Round Lot Size|Test Issue|Financial Status|CQS Symbol|NASDAQ Symbol|NextShares")
ROW = "Y|XYZ.A|Example class A|N||N|100|N||XYZ.A|XYZ.A|N"
FOOTER = "File Creation Time: 1018202417:02|||||"
OBSERVED = datetime(2024, 10, 21, 22, tzinfo=timezone.utc)


def directory(*lines):
    return ("\r\n".join(lines) + "\r\n").encode()


def test_delayed_copy_is_only_evidence_on_footer_day():
    body = directory(HEADER, ROW, ROW.replace("XYZ.A", "TST").replace("|N||TST", "|Y||TST"),
                     FOOTER)
    rows = listings.nasdaq_rows(body, cache_date=date(2024, 10, 21), available_at=OBSERVED)
    assert len(rows) == 1
    row = rows[0]
    assert (row["ticker"], row["valid_from"], row["valid_through"]) == (
        "XYZ.A", date(2024, 10, 18), date(2024, 10, 18))
    assert row["available_at"] == OBSERVED
    assert row["source_sha256"] == hashlib.sha256(body).hexdigest()
    assert row["exchange"] == "N" and row["is_etf"] is False


@pytest.mark.parametrize("lines", [
    (HEADER, ROW), (HEADER, ROW, "File Creation Time: 1021202425:01|||||"),
    (HEADER, ROW, "File Creation Time: 1022202417:01|||||"), (HEADER, ROW, ROW, FOOTER),
    (HEADER, ROW[:-2], FOOTER), (HEADER, ROW.replace("|100|N|", "|100|?|"), FOOTER),
    (HEADER, FOOTER), (HEADER.replace("ETF", "Other"), ROW, FOOTER),
])
def test_bad_directory_refuses_instead_of_filling_gaps(lines):
    with pytest.raises(ValueError):
        listings.nasdaq_rows(directory(*lines), cache_date=OBSERVED.date(), available_at=OBSERVED)


def test_coverage_intervals_preserve_reuse_and_do_not_project_open_ends():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("supported.csv",
                   "ticker,exchange,assetType,priceCurrency,startDate,endDate\n"
                   "ONE,NYSE,Stock,USD,2020-01-01,2022-01-30\n"
                   "ONE,NASDAQ,Stock,USD,2024-03-03,\n")
    body = buf.getvalue()
    sha = hashlib.sha256(body).hexdigest()
    rows = listings.tiingo_rows(body, expected_sha256=sha, available_at=OBSERVED)
    assert [(r["ticker"], r["exchange"], r["valid_from"], r["valid_through"]) for r in rows] == [
        ("ONE", "NYSE", date(2020, 1, 1), date(2022, 1, 30)),
        ("ONE", "NASDAQ", date(2024, 3, 3), date(2024, 3, 3)),
    ]
    assert rows[0]["end_reported"] and not rows[1]["end_reported"]
    assert rows[0]["available_at"] == OBSERVED and rows[0]["is_etf"] is None
    with pytest.raises(ValueError):
        listings.tiingo_rows(body, expected_sha256="0" * 64, available_at=OBSERVED)


def test_availability_requires_an_explicit_consistent_clock():
    body = directory(HEADER, ROW, FOOTER)
    for clock in (OBSERVED.replace(tzinfo=None), OBSERVED.replace(day=15)):
        with pytest.raises(ValueError):
            listings.nasdaq_rows(body, cache_date=OBSERVED.date(), available_at=clock)


def test_receipt_must_not_precede_even_same_day_creation_clock():
    day = date(2024, 10, 18)
    body = directory(HEADER, ROW, FOOTER)
    with pytest.raises(ValueError):
        listings.nasdaq_rows(body, cache_date=day,
                             available_at=datetime(2024, 10, 18, 21, 1, tzinfo=timezone.utc))
    assert listings.nasdaq_rows(body, cache_date=day, available_at=datetime(
        2024, 10, 18, 21, 2, tzinfo=timezone.utc))[0]["valid_from"] == day
