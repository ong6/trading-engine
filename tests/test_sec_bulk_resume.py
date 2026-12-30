"""An interrupted SEC archive restarts at its last committed batch."""
from __future__ import annotations

import json
import zipfile

import pytest

from engine import free_sec_bulk as bulk
from engine.lib import db


def _archive(path, kind, ciks=(1, 2, 3, 4)):
    with zipfile.ZipFile(path, "w") as archive:
        for cik in ciks:
            accession = f"{cik:010d}-24-000001"
            if kind == "companyfacts":
                payload = {"cik": cik, "facts": {"us-gaap": {"Assets": {"units": {"USD": [{
                    "end": "2024-03-31", "val": cik, "form": "10-Q", "accn": accession,
                    "filed": "2024-05-01",
                }]}}}}}
            else:
                payload = {"cik": cik, "filings": {"recent": {
                    "accessionNumber": [accession], "filingDate": ["2024-05-01"],
                    "form": ["8-K"], "items": ["2.02"],
                    "acceptanceDateTime": ["2024-05-01T15:30:00Z" if cik % 2 else ""],
                }, "files": [{"name": f"CIK{cik:010d}-submissions-001.json"}]}}
            archive.writestr(f"CIK{cik:010d}.json", json.dumps(payload))


@pytest.mark.parametrize("kind,table,counter", [
    ("submissions", "sec_submission_index", "filings"),
    ("companyfacts", "sec_facts", "facts"),
])
def test_resume_skips_only_committed_prefix(tmp_path, monkeypatch, kind, table, counter):
    path, store = tmp_path / "input.zip", tmp_path / "research.duckdb"
    _archive(path, kind)
    load = getattr(bulk, f"load_{kind}_zip")
    parse_name = f"parse_{kind}_document"
    parse = getattr(bulk, parse_name)
    visited = []

    def interrupt(body, *, expected_cik):
        visited.append(expected_cik)
        if expected_cik == 4:
            raise ValueError("interrupted third-party input")
        return parse(body, expected_cik=expected_cik)

    monkeypatch.setattr(bulk, "BATCH_MEMBER_LIMIT", 2, raising=False)
    monkeypatch.setattr(bulk, parse_name, interrupt)
    with db.connect(store) as con:
        with pytest.raises(ValueError, match="interrupted"):
            load(con, path)
    assert visited == [1, 2, 3, 4]

    def finish(body, *, expected_cik):
        visited.append(expected_cik)
        return parse(body, expected_cik=expected_cik)

    monkeypatch.setattr(bulk, parse_name, finish)
    with db.connect(store) as con:
        assert con.execute(f"SELECT count(*) FROM {table}").fetchone() == (2,)
        if kind == "submissions":
            assert con.execute("SELECT count(*) FROM sec_submission_pages").fetchone() == (2,)
        visited.clear()
        result = load(con, path)
        assert visited == [3, 4]
        assert result["resumed"] and result[counter] == result["members"] == 4
        assert result["inserted"] == 2
        if kind == "submissions":
            assert result["events_missing_acceptance"] == 2
            assert result["page_references"] == 4
            assert result["events_inserted"] == 1
        assert load(con, path)["inserted"] == 0
        assert visited == [3, 4]

        _archive(path, kind, ciks=(1, 2, 3, 4, 5))
        visited.clear()
        result = load(con, path)
        assert visited == [1, 2, 3, 4, 5]
        assert not result["resumed"] and result["inserted"] == 1
        assert result[counter] == result["members"] == 5


@pytest.mark.parametrize("kind,table,flush", [
    ("submissions", "sec_submission_index", "_flush_submissions"),
    ("companyfacts", "sec_facts", "_flush_facts"),
])
def test_batch_failure_rolls_back_rows_and_cursor(tmp_path, monkeypatch, kind, table, flush):
    path = tmp_path / "input.zip"
    _archive(path, kind)
    original = getattr(bulk, flush)

    def fail_after_rows(*args):
        original(*args)
        raise ValueError("interrupted during write")

    load = getattr(bulk, f"load_{kind}_zip")
    with db.connect(tmp_path / "research.duckdb") as con:
        with monkeypatch.context() as m:
            m.setattr(bulk, flush, fail_after_rows)
            with pytest.raises(ValueError, match="interrupted"):
                load(con, path)
        assert con.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        assert load(con, path)["inserted"] == 4


def test_marker_cannot_skip_a_different_digest_or_kind(tmp_path):
    path = tmp_path / "input.zip"
    _archive(path, "companyfacts")
    with db.connect(tmp_path / "research.duckdb") as con:
        assert bulk.load_companyfacts_zip(con, path)["inserted"] == 4
        with pytest.raises(bulk.FreeSourceError, match="kind differs"):
            bulk.load_submissions_zip(con, path)
        sha = bulk._sha256(path)
        _archive(path, "companyfacts", (5,))
        with pytest.raises(bulk.FreeSourceError, match="digest differs"):
            bulk.load_companyfacts_zip(con, path, source_sha256=sha)


def test_embedded_page_is_transactional_and_content_checked(tmp_path, monkeypatch):
    path = tmp_path / "submissions.zip"
    _archive(path, "submissions", (1,))
    name = "CIK0000000001-submissions-001.json"
    body = json.dumps({"accessionNumber": ["0000000001-23-000001"],
                       "filingDate": ["2023-01-11"], "form": ["10-K"]}).encode()
    with db.connect(tmp_path / "research.duckdb") as con:
        bulk.load_submissions_zip(con, path)
        with pytest.raises(bulk.FreeSourceError, match="digest differs"):
            bulk.load_submission_page_body(con, body, name=name, cik=1, source_sha256="bad")
        original = bulk._flush_submissions

        def fail_after_rows(*args):
            original(*args)
            raise ValueError("interrupted during write")

        with monkeypatch.context() as m:
            m.setattr(bulk, "_flush_submissions", fail_after_rows)
            with pytest.raises(ValueError, match="interrupted"):
                bulk.load_submission_page_body(con, body, name=name, cik=1)
        assert bulk.pending_submission_pages(con) == [(name, 1)]
        assert con.execute("SELECT count(*) FROM sec_submission_index").fetchone() == (1,)
        assert bulk.load_submission_page_body(con, body, name=name, cik=1)["inserted"] == 1
        assert bulk.load_submission_page_body(con, body, name=name, cik=1)["resumed"]
        assert bulk.pending_submission_pages(con) == []
