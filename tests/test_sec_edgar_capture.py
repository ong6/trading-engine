"""SEC acceptance-time forward capture tests."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from tools import sec_edgar_capture

NOW = datetime(2026, 9, 23, 12, tzinfo=timezone.utc)


def _response(payload, *, seconds=0):
    return sec_edgar_capture.Response(
        json.dumps(payload).encode(), "application/json", 200, NOW,
        NOW + timedelta(seconds=seconds),
    )


def _mapping():
    return _response({"0": {"cik_str": 320193, "ticker": "AAPL",
                            "title": "Apple Inc."}})


def _submissions(*, accepted="2026-09-22T16:30:01.000Z"):
    return _response({
        "cik": "0000320193", "filings": {"recent": {
            "accessionNumber": ["0000320193-26-000001", "0000320193-26-000002"],
            "filingDate": ["2026-09-22", "2026-09-22"],
            "reportDate": ["2026-06-30", "2026-09-22"],
            "acceptanceDateTime": [accepted, "2026-09-22T17:00:00.000Z"],
            "form": ["10-Q", "4"],
            "primaryDocument": ["aapl-20260630.htm", "ownership.xml"],
        }},
    }, seconds=1)


def test_sec_capture_retains_acceptance_time_and_current_map_limit(con):
    calls = []

    def fetch(url):
        calls.append(url)
        return _mapping() if url == sec_edgar_capture.TICKERS_URL else _submissions()

    result = sec_edgar_capture.capture(
        con, ["AAPL"], fetch=fetch, sleep=lambda _seconds: None,
        ingested_at=NOW + timedelta(seconds=2),
    )

    assert result == {
        "status": "complete", "ticker_count": 1, "request_count": 2,
        "filing_fact_count": 1, "failures": [],
        "historical_membership_authority": False, "execution_authority": "none",
    }
    assert len(calls) == 2
    filing = con.execute(
        "SELECT event_at,published_at,available_at,normalized_payload "
        "FROM bitemporal_facts WHERE fact_type LIKE 'sec.filing:%'"
    ).fetchone()
    # The label's wall clock is read as New York time (engine.sec_acceptance rule 2).
    assert filing[:3] == (datetime(2026, 6, 30), datetime(2026, 9, 22, 20, 30, 1),
                          NOW.replace(tzinfo=None) + timedelta(seconds=1))
    assert json.loads(filing[3])["accession"] == "0000320193-26-000001"
    assert con.execute("SELECT COUNT(*) FROM source_response_receipts").fetchone() == (2,)


def test_sec_capture_keeps_invalid_response_receipt_but_no_filing(con):
    def fetch(url):
        return _mapping() if url == sec_edgar_capture.TICKERS_URL else _response({"bad": True}, seconds=1)

    result = sec_edgar_capture.capture(
        con, ["AAPL"], fetch=fetch, sleep=lambda _seconds: None,
        ingested_at=NOW + timedelta(seconds=2),
    )

    assert result["status"] == "partial" and len(result["failures"]) == 1
    assert "receipt_sha256" in result["failures"][0]
    assert con.execute(
        "SELECT COUNT(*) FROM bitemporal_facts WHERE fact_type LIKE 'sec.filing:%'"
    ).fetchone() == (0,)
    assert con.execute("SELECT COUNT(*) FROM source_response_receipts").fetchone() == (2,)


def test_sec_filing_rejects_label_far_before_filing_date():
    bad = _submissions(accepted="2026-09-14T16:00:00.000Z")
    try:
        sec_edgar_capture.filing_facts(bad, "AAPL", "0000320193")
    except sec_edgar_capture.SecCaptureError as exc:
        assert "identity" in str(exc)
    else:
        raise AssertionError("a label a week before its filing date must fail")


def test_sec_filing_accepts_label_dated_after_filing_and_caps_at_receipt():
    # 0001493152-26-037377: accepted 2026-08-12 16:30:31 ET, filing date 2026-08-12, live
    # label 2026-08-13T00:30:31Z (ET plus twice the offset). The old date check rejected the
    # whole response; a receipt earlier than the label reading caps the clock.
    late = _submissions(accepted="2026-09-23T00:30:31.000Z")
    facts = sec_edgar_capture.filing_facts(late, "AAPL", "0000320193")
    assert facts[0]["acceptance_datetime"] == "2026-09-23T04:30:31+00:00"
    early_receipt = sec_edgar_capture.Response(
        late.body, late.content_type, 200, NOW, datetime(2026, 9, 23, 2, tzinfo=timezone.utc))
    capped = sec_edgar_capture.filing_facts(early_receipt, "AAPL", "0000320193")
    assert capped[0]["acceptance_datetime"] == "2026-09-23T02:00:00+00:00"


def test_sec_fetch_requires_operator_contact_identity(monkeypatch):
    monkeypatch.delenv("TRADING_ENGINE_SEC_USER_AGENT", raising=False)
    try:
        sec_edgar_capture._user_agent()
    except sec_edgar_capture.SecCaptureError as exc:
        assert "contact identity is required" in str(exc)
    else:
        raise AssertionError("SEC fetch must not run without an operator contact identity")
    monkeypatch.setenv("TRADING_ENGINE_SEC_USER_AGENT", "unmonitored-identity")
    try:
        sec_edgar_capture._user_agent()
    except sec_edgar_capture.SecCaptureError:
        pass
    else:
        raise AssertionError("SEC identity must include a monitored email contact")
    monkeypatch.setenv("TRADING_ENGINE_SEC_USER_AGENT", "Research Example contact@example.test")
    assert sec_edgar_capture._user_agent() == os.environ["TRADING_ENGINE_SEC_USER_AGENT"]


def test_sec_cli_waits_without_a_candidate_cohort(tmp_path, capsys):
    database = tmp_path / "empty.duckdb"
    from engine.lib import db

    con = db.connect(database)
    con.close()
    assert sec_edgar_capture.main(["--database", str(database)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "waiting"
    assert result["historical_membership_authority"] is False


def test_sec_capture_records_after_cutoff_filing_dated_next_session(con):
    # Accepted Friday 2026-09-18 17:45 ET (label wall clock); filing and report date are the
    # following Monday. The old date check rejected the ticker; the event time is now bounded
    # by the publication instant so the fact stays consistent.
    payload = {"cik": "0000320193", "filings": {"recent": {
        "accessionNumber": ["0000320193-26-000003"], "filingDate": ["2026-09-21"],
        "reportDate": ["2026-09-21"], "acceptanceDateTime": ["2026-09-18T17:45:00.000Z"],
        "form": ["8-K"], "primaryDocument": ["aapl-8k.htm"],
    }}}

    def fetch(url):
        return _mapping() if url == sec_edgar_capture.TICKERS_URL else _response(payload, seconds=1)

    result = sec_edgar_capture.capture(
        con, ["AAPL"], fetch=fetch, sleep=lambda _seconds: None,
        ingested_at=NOW + timedelta(seconds=2),
    )
    assert result["status"] == "complete" and result["filing_fact_count"] == 1
    assert con.execute(
        "SELECT event_at,published_at FROM bitemporal_facts WHERE fact_type LIKE 'sec.filing:%'"
    ).fetchone() == (datetime(2026, 9, 18, 21, 45), datetime(2026, 9, 18, 21, 45))


def test_sec_capture_reuses_recent_ticker_map_and_refetches_after_ttl(con):
    calls = []
    map_payload = {
        "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
        "1": {"cik_str": 789019, "ticker": "MSFT", "title": "Microsoft Corp"},
    }

    def sub_payload(cik, accession):
        return {
            "cik": cik, "filings": {"recent": {
                "accessionNumber": [accession], "filingDate": ["2026-09-22"],
                "reportDate": ["2026-09-22"], "acceptanceDateTime": ["2026-09-22T16:30:01.000Z"],
                "form": ["8-K"], "primaryDocument": ["filing.htm"],
            }},
        }

    def make_fetch(ts):
        def fetch(url):
            calls.append(url)
            if url == sec_edgar_capture.TICKERS_URL:
                return sec_edgar_capture.Response(
                    json.dumps(map_payload).encode(), "application/json", 200, ts, ts,
                )
            cik = "0000320193" if "320193" in url else "0000789019"
            acc = "0000320193-26-000001" if cik == "0000320193" else "0000789019-26-000001"
            return sec_edgar_capture.Response(
                json.dumps(sub_payload(cik, acc)).encode(), "application/json", 200,
                ts, ts + timedelta(seconds=1),
            )
        return fetch

    first = sec_edgar_capture.capture(
        con, ["AAPL"], fetch=make_fetch(NOW), sleep=lambda _s: None,
        ingested_at=NOW + timedelta(seconds=2),
    )
    assert first["request_count"] == 2
    assert calls.count(sec_edgar_capture.TICKERS_URL) == 1

    later_15m = NOW + timedelta(minutes=15)
    second = sec_edgar_capture.capture(
        con, ["AAPL", "MSFT"], fetch=make_fetch(later_15m), sleep=lambda _s: None,
        ingested_at=later_15m + timedelta(seconds=2),
    )
    assert second["status"] == "complete" and second["request_count"] == 2
    assert calls.count(sec_edgar_capture.TICKERS_URL) == 1
    assert con.execute(
        "SELECT COUNT(*) FROM source_response_receipts "
        "WHERE dataset='sec_current_ticker_map'"
    ).fetchone() == (1,)
    assert con.execute(
        "SELECT COUNT(*) FROM bitemporal_facts "
        "WHERE fact_type='sec.current_ticker_mapping'"
    ).fetchone() == (2,)

    after_ttl = NOW + timedelta(hours=24, minutes=1)
    third = sec_edgar_capture.capture(
        con, ["AAPL"], fetch=make_fetch(after_ttl), sleep=lambda _s: None,
        ingested_at=after_ttl + timedelta(seconds=2),
    )
    assert third["status"] == "complete" and third["request_count"] == 2
    assert calls.count(sec_edgar_capture.TICKERS_URL) == 2
    assert con.execute(
        "SELECT COUNT(*) FROM source_response_receipts "
        "WHERE dataset='sec_current_ticker_map'"
    ).fetchone() == (2,)


def test_sec_filing_facts_bounds_historical_filings_by_lookback_window():
    payload = {
        "cik": "0000320193", "filings": {"recent": {
            "accessionNumber": [
                "0000320193-26-000001", "0000320193-26-000002",
                "0000320193-26-000003", "0000320193-99-000004",
            ],
            "filingDate": ["2026-09-22", "2026-06-25", "2026-06-24", "1999-12-31"],
            "reportDate": ["2026-09-22", "2026-06-25", "2026-06-24", "1999-12-31"],
            "acceptanceDateTime": [
                "2026-09-22T16:30:01.000Z", "2026-06-25T16:30:01.000Z",
                "2026-06-24T16:30:01.000Z", "1999-12-31T16:30:01.000Z",
            ],
            "form": ["8-K", "10-Q", "8-K", "10-K"],
            "primaryDocument": ["a.htm", "b.htm", "c.htm", "d.htm"],
        }},
    }
    response = _response(payload, seconds=1)
    bounded = sec_edgar_capture.filing_facts(response, "AAPL", "0000320193")
    assert [item["accession"] for item in bounded] == [
        "0000320193-26-000001", "0000320193-26-000002",
    ]
    unbounded = sec_edgar_capture.filing_facts(
        response, "AAPL", "0000320193", max_filing_age_days=None,
    )
    assert len(unbounded) == 4


def test_sec_capture_preserves_day1_capped_acceptance_without_day2_revision(con):
    payload = {
        "cik": "0000320193", "filings": {"recent": {
            "accessionNumber": ["0000320193-26-000099"],
            "filingDate": ["2026-09-22"],
            "reportDate": ["2026-09-22"],
            "acceptanceDateTime": ["2026-09-23T00:30:31.000Z"],
            "form": ["8-K"],
            "primaryDocument": ["aapl-8k.htm"],
        }},
    }
    day1 = datetime(2026, 9, 23, 2, 0, tzinfo=timezone.utc)
    day2 = datetime(2026, 9, 24, 14, 0, tzinfo=timezone.utc)

    def fetch_at(ts):
        def fetch(url):
            if url == sec_edgar_capture.TICKERS_URL:
                return sec_edgar_capture.Response(
                    _mapping().body, "application/json", 200, ts, ts,
                )
            return sec_edgar_capture.Response(
                json.dumps(payload).encode(), "application/json", 200, ts, ts,
            )
        return fetch

    first = sec_edgar_capture.capture(
        con, ["AAPL"], fetch=fetch_at(day1), sleep=lambda _s: None,
        ingested_at=day1 + timedelta(seconds=1),
    )
    second = sec_edgar_capture.capture(
        con, ["AAPL"], fetch=fetch_at(day2), sleep=lambda _s: None,
        ingested_at=day2 + timedelta(seconds=1),
    )
    assert first["status"] == second["status"] == "complete"
    rows = con.execute(
        "SELECT revision, published_at, available_at, normalized_payload "
        "FROM bitemporal_facts WHERE fact_type='sec.filing:0000320193-26-000099' "
        "ORDER BY revision"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0][:3] == (1, datetime(2026, 9, 23, 2, 0), datetime(2026, 9, 23, 2, 0))
    assert json.loads(rows[0][3])["acceptance_datetime"] == "2026-09-23T02:00:00+00:00"
