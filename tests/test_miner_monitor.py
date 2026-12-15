"""Tests for miner evidence monitoring."""

import json
from datetime import datetime

import pytest

from engine import queue_runner
from server import (
    miner_monitor,
    read_model_utils,
)


def _miner_meta(last_run="2026-09-07T23:00:00+00:00"):
    return {
        "intraday": {
            "last_run": last_run,
            "tickers_requested": 2,
            "tickers_with_data": 2,
            "failed_tickers": 0,
            "failed_batches": 0,
        },
        "signals_incremental": {
            "last_run": last_run,
            "rows_inserted": 1,
            "warnings": [],
            "sources": {"vix": {"status": "ok", "rows_fetched": 2, "rows_inserted": 1}},
        },
        "earnings": {
            "last_run": last_run,
            "pulled_this_run": 2,
            "with_upcoming_date": 1,
            "no_upcoming_date": 1,
            "failed_tickers": 0,
        },
        "fundamentals": {
            "last_run": last_run,
            "pulled_this_run": 2,
            "with_data": 2,
            "with_market_cap": 1,
            "failed_tickers": 0,
        },
        "tradingview_history": {
            "last_run": last_run,
            "attempted_this_run": 2,
            "completed_this_run": 1,
            "empty_this_run": 1,
            "failed_this_run": 0,
            "unresolved_failed_windows": 0,
        },
    }


def _setup_miner_jobs(con, *, state="done", progress="complete", last_error=None):
    con.execute(
        "CREATE TABLE jobs (id BIGINT, kind VARCHAR, params VARCHAR, state VARCHAR, "
        "progress VARCHAR, created_at TIMESTAMP, updated_at TIMESTAMP, last_error VARCHAR)"
    )
    con.executemany(
        "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                job_id,
                kind,
                (json.dumps(miner_monitor._SCHEDULED_MINER_PARAMS[kind])
                 if miner_monitor._SCHEDULED_MINER_PARAMS[kind] else "{}"),
                state,
                progress,
                datetime(2026, 9, 7, 22),
                datetime(2026, 9, 7, 23),
                last_error,
            )
            for job_id, kind in enumerate(
                ("intraday", "signals", "earnings", "fundamentals",
                 "tradingview_history"), start=1
            )
        ],
    )


def test_miner_evidence_contract_matches_nightly_queue_plan():
    planned = {
        kind: json.loads(params)
        for kind, _priority, params in queue_runner.NIGHTLY_PLAN + queue_runner.NIGHTLY_FRIDAY_PLAN
    }

    assert miner_monitor._SCHEDULED_MINER_PARAMS == planned


def test_miner_evidence_status_requires_current_coherent_metadata(con):
    _setup_miner_jobs(con)

    result = miner_monitor.evidence_status(_miner_meta(), con)

    assert result["status"] == "current"
    assert result["current"] == result["expected"] == 5
    assert set(result["miners"]) == {
        "intraday", "signals", "earnings", "fundamentals",
        "tradingview_history"}
    assert all(item["status"] == "current" for item in result["miners"].values())


def test_miner_evidence_status_rejects_unsafe_scheduled_job_identifier(con):
    _setup_miner_jobs(con)
    con.execute(
        "UPDATE jobs SET id = ? WHERE kind = 'fundamentals'",
        [read_model_utils.PUBLIC_SAFE_INTEGER_MAX + 1],
    )

    with pytest.raises(ValueError, match="public identifier is invalid"):
        miner_monitor.evidence_status(_miner_meta(), con)


def test_miner_evidence_status_rejects_unsafe_published_count(con):
    _setup_miner_jobs(con)
    meta = _miner_meta()
    unsafe = read_model_utils.PUBLIC_SAFE_INTEGER_MAX + 1
    meta["intraday"].update(tickers_requested=unsafe, tickers_with_data=unsafe)

    result = miner_monitor.evidence_status(meta, con)

    assert result["status"] == "invalid"
    assert result["miners"]["intraday"]["reason"] == "evidence-invalid"


def test_miner_evidence_status_exposes_missing_weekly_block(con):
    _setup_miner_jobs(con)
    meta = _miner_meta()
    del meta["fundamentals"]

    result = miner_monitor.evidence_status(meta, con)

    assert result["status"] == "incomplete"
    assert result["current"] == 4
    assert result["miners"]["fundamentals"] == {
        "status": "missing",
        "job_id": 4,
        "job_state": "done",
        "job_updated_at": "2026-09-07T23:00:00",
        "reason": "evidence-missing",
    }


@pytest.mark.parametrize(
    ("mutate", "expected_status", "expected_reason"),
    [
        (
            lambda meta: meta["intraday"].update(last_run="2026-09-07T21:59:59+00:00"),
            "stale",
            "evidence-predates-latest-job",
        ),
        (
            lambda meta: meta["intraday"].update(last_run="20260907T230000+00:00"),
            "invalid",
            "evidence-invalid",
        ),
        (
            lambda meta: meta["earnings"].update(with_upcoming_date=2),
            "invalid",
            "evidence-invalid",
        ),
        (
            lambda meta: meta["fundamentals"].update(failed_tickers=1, with_data=1),
            "issues",
            "miner-reported-failures",
        ),
        (
            lambda meta: meta["signals_incremental"]["warnings"].append("source gap"),
            "issues",
            "miner-reported-failures",
        ),
    ],
)
def test_miner_evidence_status_fails_closed_on_bad_evidence(
    con, mutate, expected_status, expected_reason
):
    _setup_miner_jobs(con)
    meta = _miner_meta()
    mutate(meta)

    result = miner_monitor.evidence_status(meta, con)

    assert result["status"] == expected_status
    affected = [item for item in result["miners"].values() if item["status"] != "current"]
    assert len(affected) == 1
    assert affected[0]["reason"] == expected_reason


def test_tradingview_refusals_are_reported_apart_from_failures(con):
    # Historical failed attempts resolved by refusals do not degrade a clean slice.
    _setup_miner_jobs(con)
    meta = _miner_meta()
    meta["tradingview_history"].update(
        refused_this_run=0, refused_windows=9,
        attempts={"complete": 100, "empty": 5, "failed": 112, "refused": 9})

    result = miner_monitor.evidence_status(meta, con)

    assert result["status"] == "current"
    assert result["miners"]["tradingview_history"]["status"] == "current"
    assert result["miners"]["tradingview_history"]["refused_windows"] == 9


@pytest.mark.parametrize("new_refusals", [1, 19])
def test_tradingview_new_refusals_degrade_status_without_claiming_failure(con, new_refusals):
    _setup_miner_jobs(con)
    meta = _miner_meta()
    meta["tradingview_history"].update(
        attempted_this_run=2 + new_refusals, refused_this_run=new_refusals,
        refused_windows=19)

    result = miner_monitor.evidence_status(meta, con)

    assert result["status"] == "issues"
    assert result["miners"]["tradingview_history"]["reason"] == "miner-reported-refusals"
    assert result["miners"]["tradingview_history"]["refused_windows"] == 19


@pytest.mark.parametrize("failure", [{"failed_this_run": 1, "attempted_this_run": 4},
                                     {"unresolved_failed_windows": 1}])
def test_tradingview_failures_still_show_beside_refusals(con, failure):
    _setup_miner_jobs(con)
    meta = _miner_meta()
    meta["tradingview_history"].update(
        attempted_this_run=3, refused_this_run=1, refused_windows=9)
    meta["tradingview_history"].update(failure)

    result = miner_monitor.evidence_status(meta, con)

    assert result["status"] == "issues"
    assert result["miners"]["tradingview_history"]["reason"] == "miner-reported-failures"


def test_tradingview_intentional_pause_is_current_without_a_queue_job(con, monkeypatch):
    monkeypatch.setattr(miner_monitor, "_tradingview_collection_enabled", lambda: False)
    _setup_miner_jobs(con)
    con.execute("DELETE FROM jobs WHERE kind='tradingview_history'")
    meta = _miner_meta()
    meta["tradingview_history"] = {
        "status": "paused", "reason": "no_registered_reader",
        "collection_enabled": False, "cohort_id": "liquid-current-v1",
        "last_run": "2026-09-07T23:00:00+00:00",
    }
    result = miner_monitor.evidence_status(meta, con)
    assert result["status"] == "current"
    assert result["current"] == result["expected"] == 5
    assert result["miners"]["tradingview_history"] == {
        "status": "paused", "reason": "intentionally-paused",
        "evidence_at": "2026-09-07T23:00:00+00:00",
    }


def test_reenabled_tradingview_reports_later_failed_job_not_stale_pause(con, monkeypatch):
    _setup_miner_jobs(con)
    con.execute(
        "UPDATE jobs SET state='failed', progress='startup', "
        "updated_at=TIMESTAMP '2026-09-08 00:00:00', last_error='import failed' "
        "WHERE kind='tradingview_history'"
    )
    meta = _miner_meta()
    meta["tradingview_history"] = {
        "status": "paused", "reason": "no_registered_reader",
        "collection_enabled": False, "cohort_id": "liquid-current-v1",
        "last_run": "2026-09-07T23:00:00+00:00",
    }
    monkeypatch.setattr(miner_monitor, "_tradingview_collection_enabled", lambda: True)
    assert miner_monitor._tradingview_collection_enabled() is True

    result = miner_monitor.evidence_status(meta, con)
    assert result["status"] == "failed"
    assert result["miners"]["tradingview_history"] == {
        "status": "failed", "job_id": 5, "job_state": "failed",
        "job_updated_at": "2026-09-08T00:00:00",
        "reason": "latest-job-not-done", "progress": "startup",
        "last_error": "import failed",
    }


def test_miner_evidence_status_prioritizes_nonterminal_queue_state(con):
    _setup_miner_jobs(con)
    con.execute("UPDATE jobs SET state='running', progress='25/100' WHERE kind='earnings'")

    result = miner_monitor.evidence_status(_miner_meta(), con)

    assert result["status"] == "updating"
    assert result["miners"]["earnings"]["status"] == "running"
    assert result["miners"]["earnings"]["reason"] == "latest-job-not-done"
    assert result["miners"]["earnings"]["progress"] == "25/100"


def test_miner_evidence_status_ignores_later_ad_hoc_job(con):
    _setup_miner_jobs(con)
    con.execute(
        "INSERT INTO jobs VALUES "
        '(99, \'signals\', \'{"mode":"incremental","only":"vix"}\', '
        "'running', 'started', TIMESTAMP '2026-09-08 01:00:00', "
        "TIMESTAMP '2026-09-08 01:01:00', NULL)"
    )

    result = miner_monitor.evidence_status(_miner_meta(), con)

    assert result["status"] == "current"
    assert result["miners"]["signals"]["job_id"] == 2


def test_miner_evidence_status_ignores_ambiguous_scheduled_job_params(con):
    _setup_miner_jobs(con)
    con.execute(
        "UPDATE jobs SET params = ? WHERE kind = 'signals'",
        ['{"mode":"incremental","mode":"incremental"}'],
    )

    result = miner_monitor.evidence_status(_miner_meta(), con)

    assert result["status"] == "incomplete"
    assert result["miners"]["signals"] == {
        "status": "missing",
        "reason": "job-missing",
    }


def test_latest_scheduled_jobs_stream_until_all_miner_kinds_are_found():
    canonical = {
        "signals": '{"mode":"incremental"}',
        "intraday": "{}",
        "earnings": "{}",
        "fundamentals": "{}",
        "tradingview_history": json.dumps(
            miner_monitor._SCHEDULED_MINER_PARAMS["tradingview_history"]),
    }

    class Cursor:
        def __init__(self):
            self.batches = [
                [
                    (10, 10, "not json", "failed", None, None, None, None),
                    (
                        "signals",
                        9,
                        '{"mode":"incremental","only":"vix"}',
                        "done",
                        None,
                        None,
                        None,
                        None,
                    ),
                    ("signals", 8, canonical["signals"], "done", None, None, None, None),
                ],
                [
                    ("intraday", 7, canonical["intraday"], "done", None, None, None, None),
                    ("earnings", 6, canonical["earnings"], "done", None, None, None, None),
                    ("fundamentals", 5, canonical["fundamentals"], "done", None, None, None, None),
                    ("tradingview_history", 4, canonical["tradingview_history"],
                     "done", None, None, None, None),
                    ("signals", 3, canonical["signals"], "failed", None, None, None, None),
                ],
            ]
            self.batch_sizes = []

        def fetchmany(self, size):
            self.batch_sizes.append(size)
            if not self.batches:
                raise AssertionError("scan continued after every miner kind was found")
            return self.batches.pop(0)

    class Connection:
        def __init__(self):
            self.cursor = Cursor()

        def execute(self, query):
            assert "ORDER BY id DESC" in query
            return self.cursor

    con = Connection()

    latest = miner_monitor._latest_scheduled_jobs(con)

    assert {kind: row[1] for kind, row in latest.items()} == {
        "signals": 8,
        "intraday": 7,
        "earnings": 6,
        "fundamentals": 5,
        "tradingview_history": 4,
    }
    assert con.cursor.batch_sizes == [
        miner_monitor.JOB_SCAN_BATCH_SIZE,
        miner_monitor.JOB_SCAN_BATCH_SIZE,
    ]
