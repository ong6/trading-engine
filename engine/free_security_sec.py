"""Offline SEC evidence for a dated security master, not a permanent identifier map.

Each insider submission observes one issuer/symbol on its filing date. An index
CIK is a participant: the exchange and issuer often index the same Form 25.
Neither a notice nor a last observation establishes a security's last trade.
"""
from __future__ import annotations

import hashlib
import io
import zipfile
from datetime import date, datetime, time, timedelta, timezone
from pathlib import PurePosixPath
from xml.etree import ElementTree

from engine import free_sec as sec
from engine.free_sources import FreeSourceError


def _receipt(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise FreeSourceError("an aware archive receipt time is required")
    return value.astimezone(timezone.utc)


def _window(start: date, through: date) -> None:
    if start > through:
        raise FreeSourceError("invalid SEC observation window")


def _day_end(filed: date) -> datetime:
    return datetime.combine(filed + timedelta(days=1), time.min, sec.EASTERN).astimezone(timezone.utc)


def _submissions(body: bytes):
    """Read only SUBMISSION.tsv, never transaction data, footnotes or other members."""
    if not 0 < len(body) <= sec.MAX_ZIP_BYTES:
        raise FreeSourceError("insider archive size is invalid")
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            selected = [m for m in archive.infolist()
                        if PurePosixPath(m.filename).name.upper() == "SUBMISSION.TSV"]
            if len(selected) != 1:
                raise FreeSourceError("expected one insider submission table")
            member, = selected
            path = PurePosixPath(member.filename)
            if (path.is_absolute() or ".." in path.parts or member.flag_bits & 1
                    or member.file_size > sec.MAX_ZIP_BYTES):
                raise FreeSourceError("invalid insider submission member")
            return sec._tsv(archive.read(member), frozenset({
                "ACCESSION_NUMBER", "FILING_DATE", "ISSUERCIK", "ISSUERTRADINGSYMBOL",
            }), "SUBMISSION")
    except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
        raise FreeSourceError("insider submission archive is unreadable") from exc


def insider_identifiers(body: bytes, *, received_at: datetime, start: date, through: date) -> list[dict]:
    """Preserve individual positive observations, including ticker reuse and ambiguity."""
    _window(start, through)
    seen, digest = _receipt(received_at), hashlib.sha256(body).hexdigest()
    result = []
    for source_row, row in _submissions(body):
        filed = sec._date(row["FILING_DATE"], "filing date")
        if not start <= filed <= through:
            continue
        ticker = sec._text(row["ISSUERTRADINGSYMBOL"], "issuer symbol", optional=True)
        if ticker is None:
            continue
        public_bound = sec._acceptance(row, filed) or _day_end(filed)
        result.append({
            "ticker": ticker, "cik": sec._cik(row["ISSUERCIK"], "issuer CIK"),
            "observed_on": filed, "accession": sec._accession(row["ACCESSION_NUMBER"]),
            "filing_available_at": public_bound, "available_at": max(seen, public_bound),
            "source_sha256": digest, "source_row": source_row,
        })
    return result


def notice_index(body: bytes, *, received_at: datetime, start: date, through: date) -> list[dict]:
    """Group notice references without guessing which indexed CIK is the issuer."""
    _window(start, through)
    seen, digest = _receipt(received_at), hashlib.sha256(body).hexdigest()
    notices = {}
    for row in sec.parse_form_index(body):
        filed = row["filed_date"]
        if not start <= filed <= through:
            continue
        accession = row["accession"]
        notice = notices.setdefault(accession, {
            "accession": accession, "filed": filed, "form": row["form"], "indexed_ciks": set(),
            "cik": None, "ticker": None, "exchange": None, "security_class": None,
            "filing_available_at": _day_end(filed), "available_at": max(seen, _day_end(filed)),
            "source_sha256": digest, "detail_sha256": None,
        })
        if (filed, row["form"]) != (notice["filed"], notice["form"]):
            raise FreeSourceError("inconsistent notice accession metadata")
        notice["indexed_ciks"].add(row["cik"])
    return [{**n, "indexed_ciks": sorted(n["indexed_ciks"])} for n in notices.values()]


def identify_notice(notice: dict, xml: bytes, *, received_at: datetime, url: str) -> dict:
    """Use only the referenced detail's explicit issuer/symbol; retain both receipts."""
    accession = sec._accession(notice["accession"]).replace("-", "")
    if (notice["form"] not in {"25-NSE", "25-NSE/A"} or url not in {
        f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/primary_doc.xml"
        for cik in notice["indexed_ciks"]
    }):
        raise FreeSourceError("detail URL does not identify the indexed notice")
    details = sec.parse_form25_xml(xml)
    root = ElementTree.fromstring(xml)
    if root.tag.rsplit("}", 1)[-1] != "notificationOfRemoval":
        raise FreeSourceError("expected a notification of removal")
    ciks = {sec._cik(e.text, "notice issuer CIK") for issuer in root.findall("./{*}issuer")
            for e in issuer.findall("./{*}cik") if e.text}
    # Repeated or non-issuer symbols do not grant an instrument identity.
    symbols = {sec._text(e.text, "notice symbol", optional=True)
               for node in (root, *root.findall("./{*}issuer"))
               for e in node if e.tag.rsplit("}", 1)[-1].casefold()
               in {"tickersymbol", "tradingsymbol", "issuersymbol"}}
    symbols.discard(None)
    return {**notice, "cik": next(iter(ciks)) if len(ciks) == 1 else None,
            "ticker": next(iter(symbols)) if len(ciks) == len(symbols) == 1 else None,
            "exchange": details["exchange"], "security_class": details["security_class"],
            "available_at": max(notice["available_at"], _receipt(received_at)),
            "detail_sha256": hashlib.sha256(xml).hexdigest()}
