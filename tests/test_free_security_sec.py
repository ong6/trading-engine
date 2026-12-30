"""Dated SEC references distinguish index participants from the named issuer."""
import hashlib
import io
import zipfile
from datetime import date, datetime, timezone

import pytest

from engine import free_security_sec as master
from engine.free_sources import FreeSourceError

RECEIPT = datetime(2025, 1, 18, 14, tzinfo=timezone.utc)
START, END = date(2024, 10, 1), date(2024, 12, 31)
ACCESSION = "0000000001-24-000003"
URL = f"https://www.sec.gov/Archives/edgar/data/12/{ACCESSION.replace('-', '')}/primary_doc.xml"
INDEX = "".join(f"25-NSE Entity {cik} 2024-12-03 edgar/data/{cik}/{ACCESSION}.txt\n"
                for cik in (12, 23)).encode()


def test_index_participants_are_not_an_issuer_or_proof_of_delisting():
    row, = master.notice_index(INDEX, received_at=RECEIPT, start=START, through=END)
    assert row["indexed_ciks"] == [12, 23]
    assert row["cik"] is None and row["ticker"] is None
    assert row["filed"] == date(2024, 12, 3)
    assert row["available_at"] == RECEIPT
    xml = (b"<notificationOfRemoval><exchange><cik>12</cik><entityName>Example</entityName>"
           b"</exchange><issuer><cik>23</cik></issuer><descriptionClassSecurity>Class A"
           b"</descriptionClassSecurity></notificationOfRemoval>")
    later = RECEIPT.replace(day=19)
    detail = master.identify_notice(row, xml, received_at=later, url=URL)
    assert (detail["cik"], detail["ticker"], detail["available_at"]) == (23, None, later)
    assert detail["detail_sha256"] == hashlib.sha256(xml).hexdigest()
    assert row["cik"] is None
    with_symbol = xml.replace(b"</issuer>", b"<tickerSymbol>EX-A</tickerSymbol></issuer>")
    assert master.identify_notice(row, with_symbol, received_at=later, url=URL)["ticker"] == "EX-A"
    independent = xml.replace(b"<issuer><cik>23", b"<issuer><cik>345")
    assert master.identify_notice(row, independent, received_at=later, url=URL)["cik"] == 345
    with pytest.raises(FreeSourceError, match="removal"):
        master.identify_notice(row, xml.replace(b"notificationOfRemoval", b"unrelated"),
                               received_at=later, url=URL)
    with pytest.raises(FreeSourceError, match="URL"):
        master.identify_notice(row, xml, received_at=later, url=URL.replace("/12/", "/321/"))


def _archive():
    header = "ACCESSION_NUMBER\tFILING_DATE\tISSUERCIK\tISSUERTRADINGSYMBOL\n"
    records = [
        (ACCESSION, "2024-11-01", 25, "XYZ-A"),
        ("0000000001-24-000004", "2024-11-01", 37, "XYZ-A"),
        ("0000000001-24-000005", "2024-11-02", 25, "N/A"),
        ("0000000001-24-000006", "2024-09-30", 25, "OLD"),
    ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("SUBMISSION.tsv", header + "".join(
            "\t".join(map(str, row)) + "\n" for row in records))
        archive.writestr("FOOTNOTES.tsv", b"\xff")
    return buf.getvalue()


def test_one_symbol_can_be_reported_by_multiple_issuers_on_one_day():
    rows = master.insider_identifiers(_archive(), received_at=RECEIPT, start=START, through=END)
    assert [(r["ticker"], r["cik"], r["observed_on"]) for r in rows] == [
        ("XYZ-A", 25, date(2024, 11, 1)), ("XYZ-A", 37, date(2024, 11, 1)),
    ]
    assert all(r["available_at"] == RECEIPT for r in rows)
    assert all(r["filing_available_at"] == datetime(2024, 11, 2, 4, tzinfo=timezone.utc)
               for r in rows)


def test_refuses_naive_cache_receipt_and_unordered_window():
    with pytest.raises(FreeSourceError, match="receipt"):
        master.notice_index(INDEX, received_at=RECEIPT.replace(tzinfo=None), start=START, through=END)
    with pytest.raises(FreeSourceError, match="window"):
        master.insider_identifiers(_archive(), received_at=RECEIPT, start=END, through=START)
