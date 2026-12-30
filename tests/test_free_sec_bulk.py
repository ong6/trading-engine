"""Recorded-ZIP tests for SEC bulk point-in-time facts and earnings events."""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pytest
import requests

from engine import free_sec_bulk, free_sources, raw_payload
from tools import free_sec_bulk as capture

# These writers are tested on a converted store; tests/test_raw_payload_legacy.py covers
# the legacy plain encoding they use until the conversion flag is set.
pytestmark = pytest.mark.usefixtures("zstd_raw_payloads")

CIK = 1000
CIK_NAME = "CIK0000001000.json"
FIRST = "0000001000-26-000001"
RESTATED = "0000001000-26-000002"
UNMATCHED = "0000001000-26-000003"
AMENDED = "0000001000-26-000004"
OLD = "0000001000-04-000001"
ALLOWED = datetime(2026, 10, 2, 20, 30, tzinfo=timezone.utc)


def _zip(members: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in members.items():
            archive.writestr(name, body)
    return output.getvalue()


def _write(path: Path, body: bytes) -> Path:
    path.write_bytes(body)
    return path


def _main_submissions() -> bytes:
    payload = {
        "cik": str(CIK),
        "filings": {
            "recent": {
                "accessionNumber": [FIRST, RESTATED, UNMATCHED, AMENDED, "0000001000-26-000005"],
                "filingDate": ["2026-01-10", "2026-02-10", "2026-01-11", "2026-03-10", "2026-03-11"],
                "acceptanceDateTime": [
                    "2026-01-10T15:00:00-05:00", "2026-02-10T16:30:00-05:00", "",
                    "2026-03-10T17:00:00-04:00", "2026-03-11T17:00:00-04:00",
                ],
                "form": ["10-K", "10-K/A", "10-Q", "8-K/A", "8-K"],
                "items": ["", "", "", "2.02,9.01", "5,7,12.02"],
            },
            "files": [{
                "name": "CIK0000001000-submissions-001.json",
                "filingFrom": "2004-01-01", "filingTo": "2004-12-31", "filingCount": 1,
            }],
        },
    }
    return json.dumps(payload).encode()


def _empty_submissions() -> bytes:
    return json.dumps({
        "cik": "2000",
        "filings": {"recent": {
            "accessionNumber": [], "filingDate": [], "acceptanceDateTime": [],
            "form": [], "items": [],
        }, "files": []},
    }).encode()


def _old_submissions() -> bytes:
    return json.dumps({
        "accessionNumber": [OLD, "0000001000-03-000001"],
        "filingDate": ["2004-05-05", "2003-05-05"],
        "acceptanceDateTime": ["2004-05-05T16:01:02-04:00", "2003-05-05T16:01:02-04:00"],
        "form": ["8-K", "8-K"],
        "items": ["2.02", "2.02"],
    }).encode()


def _companyfacts() -> bytes:
    observations = [
        {"start": "2025-01-01", "end": "2025-12-31", "val": 100,
         "accn": FIRST, "fy": 2025, "fp": "FY", "form": "10-K",
         "filed": "2026-01-10", "frame": "CY2025"},
        {"start": "2025-01-01", "end": "2025-12-31", "val": 110,
         "accn": RESTATED, "fy": 2025, "fp": "FY", "form": "10-K/A",
         "filed": "2026-02-10", "frame": "CY2025"},
    ]
    payload = {
        "cik": CIK, "entityName": "Acme",
        "facts": {
            "us-gaap": {
                "RevenueFromContractWithCustomerExcludingAssessedTax": {
                    "units": {"USD": observations},
                },
                "Assets": {"units": {"USD": [{
                    "end": "2025-12-31", "val": 500, "accn": UNMATCHED,
                    "fy": 1215, "fp": "Q1", "form": "10-Q", "filed": "2026-01-11",
                }]}},
                "InventoryNet": {"units": {"USD": [{
                    "end": "2025-12-31", "val": 5, "accn": FIRST,
                    "fy": 2025, "fp": "FY", "form": "10-K", "filed": "2026-01-10",
                }]}},
            },
        },
    }
    return json.dumps(payload).encode()


def test_recorded_zips_keep_restatements_and_enforce_point_in_time(tmp_path: Path):
    submissions = _write(tmp_path / "submissions.zip", _zip({
        CIK_NAME: _main_submissions(), "CIK0000002000.json": _empty_submissions(),
    }))
    facts = _write(tmp_path / "companyfacts.zip", _zip({
        CIK_NAME: _companyfacts(), "CIK0000003000.json": b"{}",
        "CIK0000004000.json": b'{"entityName":"No redundant CIK","facts":{}}',
    }))
    page_body = _old_submissions()
    page = _write(tmp_path / "old.json", page_body)
    raw_payload.seal(page, page_body)
    page.unlink()
    con = duckdb.connect()
    try:
        loaded = free_sec_bulk.load_submissions_zip(con, submissions)
        assert loaded["page_references"] == 1
        assert free_sec_bulk.pending_submission_pages(con) == [
            ("CIK0000001000-submissions-001.json", CIK)
        ]
        page_result = free_sec_bulk.load_submission_page(
            con, page, name="CIK0000001000-submissions-001.json", cik=CIK,
        )
        assert page_result["events_inserted"] == 1
        fact_result = free_sec_bulk.load_companyfacts_zip(con, facts)
        assert fact_result["facts"] == 3
        assert con.execute("SELECT COUNT(*) FROM sec_facts WHERE concept='revenue'").fetchone()[0] == 2

        assert con.execute(
            "SELECT COUNT(*) FROM sec_fundamentals_asof(?)", ["2026-01-10T19:59:59Z"]
        ).fetchone()[0] == 0
        first = con.execute(
            "SELECT value,accn FROM sec_fundamentals_asof(?) WHERE concept='revenue'",
            ["2026-01-10T20:00:00Z"],
        ).fetchone()
        assert first == (100.0, FIRST)
        restated = con.execute(
            "SELECT value,accn FROM sec_fundamentals_asof(?) WHERE concept='revenue'",
            ["2026-02-10T21:30:00Z"],
        ).fetchone()
        assert restated == (110.0, RESTATED)

        assert con.execute(
            "SELECT COUNT(*) FROM sec_fundamentals_asof(?) WHERE concept='total_assets'",
            ["2026-01-12T04:59:59Z"],
        ).fetchone()[0] == 0
        assert con.execute(
            "SELECT value,fy FROM sec_fundamentals_asof(?) WHERE concept='total_assets'",
            ["2026-01-12T05:00:00Z"],
        ).fetchone() == (500.0, None)
    finally:
        con.close()


def test_item_202_filter_keeps_amendment_and_2004_paged_history(tmp_path: Path):
    path = _write(tmp_path / "submissions.zip", _zip({CIK_NAME: _main_submissions()}))
    con = duckdb.connect()
    try:
        free_sec_bulk.load_submissions_zip(con, path)
        free_sec_bulk.load_submission_page(
            con, _write(tmp_path / "page.json", _old_submissions()),
            name="CIK0000001000-submissions-001.json", cik=CIK,
        )
        events = con.execute(
            "SELECT accession,form,items,acceptance_datetime FROM sec_earnings_events ORDER BY accession"
        ).fetchall()
    finally:
        con.close()
    assert [row[:3] for row in events] == [
        (OLD, "8-K", "2.02"), (AMENDED, "8-K/A", "2.02,9.01"),
    ]
    assert all(row[3].utcoffset() is not None for row in events)


@pytest.mark.parametrize("zone", ["UTC", "Asia/Singapore"])
@pytest.mark.parametrize("filed,midnight", [
    ("2024-11-03", "2024-11-04T05:00:00Z"), ("2024-03-10", "2024-03-11T04:00:00Z"),
])
def test_unmatched_fact_waits_for_new_york_day_end(zone, filed, midnight):
    with duckdb.connect() as con:
        con.execute(f"SET TimeZone='{zone}'")
        free_sec_bulk.init_schema(con)
        con.execute("""INSERT INTO sec_facts VALUES
            ('fact',1,'total_assets',0,'us-gaap','Assets','USD',10,NULL,'2023-12-31',
             NULL,NULL,'10-Q',?,'0000000001-24-000001',NULL,'hash','facts.json')""", [filed])
        assert con.execute("""SELECT available_at = CAST(? AS TIMESTAMPTZ) - INTERVAL '1 microsecond'
                              FROM sec_facts_available""", [midnight]).fetchone() == (True,)


@pytest.mark.parametrize("embedded", [False, True])
def test_staged_replay_never_fetches_and_needs_every_page(tmp_path, embedded, monkeypatch):
    monkeypatch.setattr(capture, "_load_contact", lambda: pytest.fail("network path"))
    page_name = "CIK0000001000-submissions-001.json"
    members = {CIK_NAME: _main_submissions()}
    if embedded:
        members[page_name] = _old_submissions()
    args = dict(submissions=_write(tmp_path / "s.zip", _zip(members)),
                companyfacts=_write(tmp_path / "f.zip", _zip({CIK_NAME: _companyfacts()})),
                pages=tmp_path / "pages", store_dir=tmp_path / "output")
    assert capture.replay(**args, apply=False)["status"] == "planned"
    assert not args["store_dir"].exists()
    if not embedded:
        with pytest.raises(free_sources.FreeSourceError, match="missing"):
            capture.replay(**args, apply=True)
        args["pages"].mkdir()
        _write(args["pages"] / page_name, _old_submissions())
    first = capture.replay(**args, apply=True)
    second = capture.replay(**args, apply=True)
    assert first["submission_pages"] == 1 and first["companyfacts"]["inserted"] == 3
    assert second["database"] == first["database"] and second["companyfacts"]["inserted"] == 0
    expected = json.dumps([[page_name, hashlib.sha256(_old_submissions()).hexdigest()]],
                          separators=(",", ":")).encode()
    assert first["submission_pages_sha256"] == hashlib.sha256(expected).hexdigest()
    if not embedded:
        _write(args["pages"] / page_name, _old_submissions() + b"\n")
        with pytest.raises(free_sources.FreeSourceError, match="changed"):
            capture.replay(**args, apply=True)


def test_ticker_history_is_copied_read_only_and_attached_to_asof(tmp_path: Path):
    free_database = tmp_path / "free.duckdb"
    free_con = duckdb.connect(str(free_database))
    try:
        free_con.execute("""CREATE TABLE free_cik_ticker_history(
            cik BIGINT,ticker VARCHAR,first_seen DATE,last_seen DATE,source VARCHAR)""")
        free_con.execute("""INSERT INTO free_cik_ticker_history VALUES
            (1000,'ACME','2020-01-01','2026-12-31','insider_submissions')""")
    finally:
        free_con.close()
    con = duckdb.connect()
    try:
        free_sec_bulk.load_submissions_zip(
            con, _write(tmp_path / "submissions.zip", _zip({CIK_NAME: _main_submissions()})),
        )
        free_sec_bulk.load_companyfacts_zip(
            con, _write(tmp_path / "facts.zip", _zip({CIK_NAME: _companyfacts()})),
        )
        assert free_sec_bulk.copy_ticker_history(con, free_database)["inserted"] == 1
        assert con.execute(
            "SELECT ticker FROM sec_fundamentals_asof(?) WHERE concept='revenue'",
            ["2026-02-11T00:00:00Z"],
        ).fetchone()[0] == "ACME"
    finally:
        con.close()
    check = duckdb.connect(str(free_database), read_only=True)
    try:
        assert check.execute("SELECT COUNT(*) FROM free_cik_ticker_history").fetchone()[0] == 1
    finally:
        check.close()


class _Clock:
    def __init__(self):
        self.value = 0.0
        self.sleeps: list[float] = []

    def monotonic(self):
        return self.value

    def sleep(self, seconds: float):
        self.sleeps.append(seconds)
        self.value += seconds


class _Response:
    def __init__(self, body: bytes = b"", *, status: int = 200, headers=None, error=False):
        self.body, self.status_code = body, status
        self.headers, self.error = headers or {}, error
        self.closed = False

    def iter_content(self, _size: int):
        yield self.body
        if self.error:
            raise requests.ConnectionError("fixture interruption")

    def close(self):
        self.closed = True


class _Session:
    def __init__(self, heads=(), gets=()):
        self.heads, self.gets = iter(heads), iter(gets)
        self.started: list[tuple[str, float, dict]] = []
        self.clock: _Clock | None = None

    def head(self, url: str, **kwargs):
        self.started.append(("HEAD", self.clock.monotonic(), kwargs["headers"]))
        return next(self.heads)

    def get(self, url: str, **kwargs):
        self.started.append(("GET", self.clock.monotonic(), kwargs["headers"]))
        return next(self.gets)


def test_bulk_client_paces_head_and_resumes_partial_with_one_session(tmp_path: Path):
    clock = _Clock()
    first_session = _Session(
        heads=[_Response(headers={"Content-Length": "6"}), _Response(headers={"Content-Length": "7"})],
        gets=[_Response(b"abc", headers={"Content-Length": "6"}, error=True)],
    )
    first_session.clock = clock
    client = capture.BulkClient(
        "Fixture Contact fixture@example.com", tmp_path, session=first_session,
        now=lambda: ALLOWED, monotonic=clock.monotonic, sleep=clock.sleep,
    )
    client.head("https://www.sec.gov/first.zip")
    client.head("https://www.sec.gov/second.zip")
    with pytest.raises(free_sources.FreeSourceError, match="interrupted"):
        client.download("https://www.sec.gov/archive.zip", suffix=".zip")
    assert [started for _method, started, _headers in first_session.started] == [0.0, 0.2, 0.4]
    assert clock.sleeps == [0.2, 0.2]
    assert all(call[2]["User-Agent"].endswith("fixture@example.com") for call in first_session.started)
    assert all(call[2]["Accept-Encoding"] == "identity" for call in first_session.started)

    second_session = _Session(gets=[_Response(
        b"def", status=206, headers={"Content-Range": "bytes 3-5/6"},
    )])
    second_session.clock = clock
    resumed = capture.BulkClient(
        "Fixture Contact fixture@example.com", tmp_path, session=second_session,
        now=lambda: ALLOWED, monotonic=clock.monotonic, sleep=clock.sleep,
    ).download("https://www.sec.gov/archive.zip", suffix=".zip")
    assert resumed.path.read_bytes() == b"abcdef"
    assert resumed.source_sha256 == hashlib.sha256(b"abcdef").hexdigest()
    assert resumed.resumed is True
    assert second_session.started[0][2]["Range"] == "bytes=3-"


def test_bulk_json_page_is_sealed_and_resumes_from_zstd(tmp_path: Path):
    body = b'{"fixture":true}'
    session = _Session(gets=[_Response(body, headers={"Content-Length": str(len(body))})])
    clock = _Clock()
    session.clock = clock
    client = capture.BulkClient(
        "Fixture Contact fixture@example.com", tmp_path, session=session,
        now=lambda: ALLOWED, monotonic=clock.monotonic, sleep=clock.sleep,
    )
    url = "https://data.sec.gov/submissions/CIK0000001000-submissions-001.json"
    downloaded = client.download(url, suffix=".json")
    assert not downloaded.path.exists()
    assert raw_payload.read(downloaded.path, expected_sha256=downloaded.source_sha256) == body

    resumed_session = _Session()
    resumed_session.clock = clock
    resumed = capture.BulkClient(
        "Fixture Contact fixture@example.com", tmp_path, session=resumed_session,
        now=lambda: ALLOWED, monotonic=clock.monotonic, sleep=clock.sleep,
    ).download(url, suffix=".json")
    assert resumed.resumed is True
    assert resumed.path == downloaded.path


def test_missing_contact_refuses_before_network_or_database(tmp_path: Path, monkeypatch, capsys):
    def missing():
        raise free_sources.FreeSourceError("SEC contact identity is missing")

    monkeypatch.setattr(capture, "_load_contact", missing)
    database = tmp_path / "sec-bulk.duckdb"
    result = capture.main([
        "capture", "--database", str(database), "--data-dir", str(tmp_path / "raw"),
        "--free-database", str(tmp_path / "free.duckdb"),
    ])
    output = json.loads(capsys.readouterr().out)
    assert result == 2
    assert output["status"] == "failed"
    assert "contact identity" in output["reason"]
    assert not database.exists()


def test_audit_measures_engine_dates_inside_sec_window(tmp_path: Path):
    sec_database = tmp_path / "sec.duckdb"
    free_database = tmp_path / "free.duckdb"
    market_database = tmp_path / "market.duckdb"
    con = duckdb.connect(str(sec_database))
    try:
        free_sec_bulk.init_schema(con)
        con.execute("""INSERT INTO sec_submission_index VALUES
            ('0000001000-26-000010',1000,'2026-01-10','2026-01-10 17:00:00+00',
             '8-K','2.02','hash','first.json'),
            ('0000001000-26-000020',1000,'2026-02-10','2026-02-10 17:00:00+00',
             '8-K','2.02','hash','second.json')""")
        con.execute("""INSERT INTO sec_earnings_events VALUES
            ('0000001000-26-000010',1000,'2026-01-10 17:00:00+00','2026-01-10',
             '8-K','2.02','hash','first.json'),
            ('0000001000-26-000020',1000,'2026-02-10 17:00:00+00','2026-02-10',
             '8-K','2.02','hash','second.json')""")
        con.execute("""INSERT INTO sec_facts VALUES
            ('fact',1000,'revenue',0,'us-gaap','Revenues','USD',10,NULL,'2025-12-31',
             2025,'FY','10-K','2026-01-10','0000001000-26-000010',NULL,'hash','fact.json')""")
    finally:
        con.close()
    con = duckdb.connect(str(free_database))
    try:
        con.execute("""CREATE TABLE free_cik_ticker_history(
            cik BIGINT,ticker VARCHAR,first_seen DATE,last_seen DATE,source VARCHAR)""")
        con.execute("""INSERT INTO free_cik_ticker_history VALUES
            (1000,'ACME','2020-01-01','2026-12-31','insider_submissions')""")
    finally:
        con.close()
    from engine.lib import db

    con = db.connect(market_database)
    try:
        con.execute("""CREATE TABLE earnings_calendar(
            ticker VARCHAR,earnings_date DATE,as_of DATE,is_estimate BOOLEAN,
            source VARCHAR,fetched_at TIMESTAMP)""")
        con.execute("""INSERT INTO earnings_calendar VALUES
            ('ACME','2026-01-11','2026-01-01',false,'fixture',now()),
            ('ACME','2026-01-11','2026-01-02',false,'fixture',now()),
            ('ACME','2026-01-13','2026-01-01',false,'fixture',now()),
            ('ACME','2026-01-30','2026-01-01',false,'fixture',now())""")
    finally:
        con.close()

    result = free_sec_bulk.audit(sec_database, free_database, market_database)
    reverse = result["engine_earnings_coverage"]
    assert (reverse["eligible"], reverse["within_1_day"], reverse["within_3_days"]) == (3, 1, 2)
    assert reverse["sample_size"] == 1
    assert reverse["sample_reasons"] == [{
        "reason": "no 8-K filed within +/-3 days for a mapped CIK", "count": 1,
    }]
    assert "Engine-date-first coverage" in capture.render_audit(result)
