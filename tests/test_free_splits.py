"""Recorded-response coverage for Massive split re-adjustment."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import duckdb
import pytest

from engine import free_sources, raw_payload
from tools import free_sources as capture
from tools import provider_contracts as contracts

# These writers are tested on a converted store; tests/test_raw_payload_legacy.py covers
# the legacy plain encoding they use until the conversion flag is set.
pytestmark = pytest.mark.usefixtures("zstd_raw_payloads")

FETCHED_BEFORE = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
FETCHED_AFTER = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
SPLIT_BODY = json.dumps({
    "status": "OK",
    "request_id": "recorded-split-page",
    "count": 1,
    "results": [{
        "ticker": "XYZ",
        "execution_date": "2026-01-05",
        "split_from": 1,
        "split_to": 4,
    }],
}, separators=(",", ":")).encode()


def _split_body(rows: list[dict], *, next_url: str | None = None) -> bytes:
    payload = {
        "status": "OK", "request_id": "recorded-split-page",
        "count": len(rows), "results": rows,
    }
    if next_url is not None:
        payload["next_url"] = next_url
    return json.dumps(payload, separators=(",", ":")).encode()


def _five_splits() -> list[dict]:
    return [
        {"ticker": f"S{index}", "execution_date": f"2026-01-0{index + 1}",
         "split_from": 1, "split_to": 2}
        for index in range(5)
    ]


def _bar_body(ticker: str, day: date) -> bytes:
    stamp = int(datetime(day.year, day.month, day.day, tzinfo=ZoneInfo("America/New_York")).timestamp() * 1000)
    return json.dumps({
        "adjusted": True, "status": "OK", "queryCount": 1, "resultsCount": 1,
        "request_id": f"bar-{ticker}",
        "results": [{
            "T": ticker, "o": 100.0, "h": 104.0, "l": 96.0, "c": 102.0,
            "v": 1000.0, "vw": 101.0, "t": stamp,
        }],
    }, separators=(",", ":")).encode()


def test_adjusted_view_applies_only_splits_unknown_when_bar_was_fetched():
    con = duckdb.connect()
    try:
        free_sources.load_daily_bars(
            con, _bar_body("XYZ", date(2026, 1, 2)),
            session_date=date(2026, 1, 2), fetched_at=FETCHED_BEFORE,
        )
        free_sources.load_daily_bars(
            con, _bar_body("XYZ", date(2026, 1, 3)),
            session_date=date(2026, 1, 3), fetched_at=FETCHED_AFTER,
        )
        result = free_sources.load_splits(con, SPLIT_BODY, fetched_at=FETCHED_AFTER)
        rows = con.execute(
            "SELECT date,o,h,l,c,volume,vwap FROM free_daily_bars_adjusted ORDER BY date"
        ).fetchall()
    finally:
        con.close()

    assert result["inserted"] == 1
    assert rows == [
        (date(2026, 1, 2), 25.0, 26.0, 24.0, 25.5, 4000.0, 25.25),
        (date(2026, 1, 3), 100.0, 104.0, 96.0, 102.0, 1000.0, 101.0),
    ]


def test_adjusted_asof_compounds_forward_splits_and_handles_reverse_and_future():
    con = duckdb.connect()
    try:
        for ticker in ("XYZ", "REV", "FUT"):
            free_sources.load_daily_bars(
                con, _bar_body(ticker, date(2026, 1, 2)),
                session_date=date(2026, 1, 2), fetched_at=FETCHED_BEFORE,
            )
        free_sources.load_splits(con, _split_body([
            {"ticker": "XYZ", "execution_date": "2026-01-05",
             "split_from": 1, "split_to": 2},
            {"ticker": "XYZ", "execution_date": "2026-01-06",
             "split_from": 1, "split_to": 3},
            {"ticker": "REV", "execution_date": "2026-01-05",
             "split_from": 10, "split_to": 1},
            {"ticker": "FUT", "execution_date": "2026-01-10",
             "split_from": 1, "split_to": 5},
        ]), fetched_at=FETCHED_AFTER)
        before = free_sources.daily_panel(
            con, date(2026, 1, 2), date(2026, 1, 2), as_of=date(2026, 1, 4)
        ).set_index("ticker")
        through = free_sources.daily_panel(
            con, date(2026, 1, 2), date(2026, 1, 2), as_of=date(2026, 1, 6)
        ).set_index("ticker")
    finally:
        con.close()

    assert before.loc["XYZ", "o"] == 100.0
    assert through.loc["XYZ", "o"] == pytest.approx(100.0 / 6.0)
    assert through.loc["XYZ", "volume"] == 6000.0
    assert through.loc["REV", "o"] == 1000.0
    assert through.loc["REV", "volume"] == 100.0
    assert through.loc["FUT", "o"] == 100.0
    assert through.loc["FUT", "volume"] == 1000.0


def test_split_correction_updates_the_active_ratio():
    corrected = _split_body([{
        "ticker": "XYZ", "execution_date": "2026-01-05",
        "split_from": 1, "split_to": 2,
    }])
    con = duckdb.connect()
    try:
        free_sources.load_daily_bars(
            con, _bar_body("XYZ", date(2026, 1, 2)),
            session_date=date(2026, 1, 2), fetched_at=FETCHED_BEFORE,
        )
        free_sources.load_splits(con, SPLIT_BODY, fetched_at=FETCHED_AFTER)
        update = free_sources.load_splits(
            con, corrected, fetched_at=FETCHED_AFTER + timedelta(days=1)
        )
        adjusted = free_sources.daily_panel(
            con, date(2026, 1, 2), date(2026, 1, 2), as_of=date(2026, 1, 6)
        ).iloc[0]
        state = con.execute("SELECT split_to,status FROM free_splits").fetchone()
    finally:
        con.close()

    assert update["updated"] == 1
    assert adjusted["o"] == 50.0
    assert state == (2.0, "active")


class Response:
    def __init__(self, body=SPLIT_BODY, *, status_code=200):
        self.content = body
        self.status_code = status_code


class Session:
    def __init__(self, body=SPLIT_BODY, *, status_code=200):
        self.urls = []
        self.body = body
        self.status_code = status_code

    def get(self, url, **_kwargs):
        self.urls.append(url)
        return Response(self.body, status_code=self.status_code)


def test_split_capture_uses_shared_limiter_and_retains_exact_body(tmp_path):
    calls = []
    session = Session()
    result = capture.capture_massive_splits(
        database=tmp_path / "free.duckdb",
        data_dir=tmp_path / "raw",
        api_key="fixture-key",
        session=session,
        now=lambda: datetime(2026, 1, 6, 7, 30, tzinfo=timezone.utc),
        rate_limit=lambda: calls.append("reserved"),
    )
    digest = hashlib.sha256(SPLIT_BODY).hexdigest()

    assert result["status"] == "complete"
    assert calls == ["reserved"]
    assert len(session.urls) == 1
    logical = tmp_path / "raw" / "massive" / "splits" / f"{digest}.json"
    assert not logical.exists()
    assert raw_payload.read(logical, expected_sha256=digest) == SPLIT_BODY


def _capture_splits(database, data_dir, body, day, *, status_code=200, max_pages=2):
    return capture.capture_massive_splits(
        database=database, data_dir=data_dir, api_key="fixture-key",
        session=Session(body, status_code=status_code),
        now=lambda: datetime(2026, 1, day, 7, 30, tzinfo=timezone.utc),
        rate_limit=lambda: None, max_pages=max_pages,
    )


def test_split_withdrawal_requires_two_safe_complete_absences_and_newer_reactivation(tmp_path):
    database, data_dir = tmp_path / "free.duckdb", tmp_path / "raw"
    all_rows = _five_splits()
    initial_body = _split_body(all_rows)
    absent_body = _split_body(all_rows[1:])
    con = duckdb.connect(str(database))
    try:
        free_sources.load_daily_bars(
            con, _bar_body("S0", date(2025, 12, 30)),
            session_date=date(2025, 12, 30),
            fetched_at=datetime(2025, 12, 30, 22, tzinfo=timezone.utc),
        )
    finally:
        con.close()
    _capture_splits(database, data_dir, initial_body, 6)
    first = _capture_splits(database, data_dir, absent_body, 7)
    replay = _capture_splits(database, data_dir, absent_body, 7)
    con = duckdb.connect(str(database), read_only=True)
    try:
        pending_adjusted = free_sources.daily_panel(
            con, date(2025, 12, 30), date(2025, 12, 30), as_of=date(2026, 1, 7)
        ).iloc[0]["o"]
    finally:
        con.close()
    second = _capture_splits(database, data_dir, absent_body, 8)
    con = duckdb.connect(str(database))
    try:
        status = con.execute(
            "SELECT status FROM free_splits WHERE ticker='S0'"
        ).fetchone()[0]
        withdrawn_raw = free_sources.daily_panel(
            con, date(2025, 12, 30), date(2025, 12, 30), as_of=date(2026, 1, 8)
        ).iloc[0]["o"]
        old_replay = free_sources.load_splits(
            con, initial_body, fetched_at=datetime(2026, 1, 6, 7, 30, tzinfo=timezone.utc)
        )
        still_withdrawn = con.execute(
            "SELECT status FROM free_splits WHERE ticker='S0'"
        ).fetchone()[0]
        newer = free_sources.load_splits(
            con, initial_body, fetched_at=datetime(2026, 1, 9, 7, 30, tzinfo=timezone.utc)
        )
        reactivated = con.execute(
            "SELECT status FROM free_splits WHERE ticker='S0'"
        ).fetchone()[0]
    finally:
        con.close()

    assert (first["pending"], first["withdrawn"], first["alarm"]) == (1, 0, None)
    assert (replay["pending"], replay["withdrawn"], replay["alarm"]) == (0, 0, None)
    assert (second["pending"], second["withdrawn"], second["alarm"]) == (0, 1, None)
    assert pending_adjusted == 50.0
    assert withdrawn_raw == 100.0
    assert status == "withdrawn"
    assert old_replay["updated"] == 0 and still_withdrawn == "withdrawn"
    assert newer["updated"] == 5 and reactivated == "active"


def test_older_absence_cannot_supersede_a_repeated_positive_split():
    rows = _five_splits()
    base = FETCHED_AFTER
    with duckdb.connect(":memory:") as con:
        free_sources.load_splits(con, _split_body(rows), fetched_at=base)
        free_sources.load_splits(con, _split_body(rows), fetched_at=base + timedelta(days=2))
        result = free_sources.reconcile_splits(
            con, observed={(r["ticker"], date.fromisoformat(r["execution_date"])) for r in rows[1:]},
            start=date(2026, 1, 1), through=base.date(), fetched_at=base + timedelta(days=1),
            source_sha256="c" * 64,
        )
        assert (result["pending"], result["withdrawn"]) == (0, 0)
        assert con.execute("SELECT DISTINCT status FROM free_splits").fetchall() == [("active",)]


def test_empty_complete_response_with_active_splits_alarms_without_pending(tmp_path, caplog):
    database, data_dir = tmp_path / "free.duckdb", tmp_path / "raw"
    _capture_splits(database, data_dir, _split_body(_five_splits()), 6)

    result = _capture_splits(database, data_dir, _split_body([]), 7)
    con = duckdb.connect(str(database), read_only=True)
    try:
        statuses = con.execute("SELECT DISTINCT status FROM free_splits").fetchall()
    finally:
        con.close()

    assert result["alarm"] and "empty complete response" in result["alarm"]
    assert statuses == [("active",)]
    assert "ALARM empty complete response" in caplog.text


def test_suspicious_absence_share_alarms_without_state_change(tmp_path):
    database, data_dir = tmp_path / "free.duckdb", tmp_path / "raw"
    rows = _five_splits()
    _capture_splits(database, data_dir, _split_body(rows), 6)

    result = _capture_splits(database, data_dir, _split_body(rows[2:]), 7)
    con = duckdb.connect(str(database), read_only=True)
    try:
        statuses = con.execute("SELECT DISTINCT status FROM free_splits").fetchall()
    finally:
        con.close()

    assert result["alarm"] and "exceeds 3 or 20%" in result["alarm"]
    assert statuses == [("active",)]


@pytest.mark.parametrize(
    ("body", "status_code", "match"),
    [
        (b'{"status":"OK","count":0}', 200, "envelope"),
        (_split_body([]), 429, "HTTP 429"),
    ],
)
def test_incomplete_or_http_failure_never_advances_withdrawal(
    tmp_path, body, status_code, match,
):
    database, data_dir = tmp_path / "free.duckdb", tmp_path / "raw"
    _capture_splits(database, data_dir, _split_body(_five_splits()), 6)

    with pytest.raises(free_sources.FreeSourceError, match=match):
        _capture_splits(database, data_dir, body, 7, status_code=status_code)
    con = duckdb.connect(str(database), read_only=True)
    try:
        statuses = con.execute("SELECT DISTINCT status FROM free_splits").fetchall()
    finally:
        con.close()
    assert statuses == [("active",)]


def test_page_cap_overflow_never_advances_withdrawal(tmp_path):
    database, data_dir = tmp_path / "free.duckdb", tmp_path / "raw"
    rows = _five_splits()
    _capture_splits(database, data_dir, _split_body(rows), 6)
    next_url = "https://api.massive.com/v3/reference/splits?cursor=next"

    with pytest.raises(free_sources.FreeSourceError, match="exceeded"):
        _capture_splits(
            database, data_dir, _split_body(rows[1:], next_url=next_url), 7,
            max_pages=1,
        )
    con = duckdb.connect(str(database), read_only=True)
    try:
        status = con.execute(
            "SELECT status FROM free_splits WHERE ticker='S0'"
        ).fetchone()[0]
    finally:
        con.close()
    assert status == "active"


def test_full_page_without_next_url_is_incomplete(tmp_path, monkeypatch):
    database, data_dir = tmp_path / "free.duckdb", tmp_path / "raw"
    rows = _five_splits()
    _capture_splits(database, data_dir, _split_body(rows), 6)
    monkeypatch.setattr(free_sources, "MAX_SPLIT_RESULTS", 4)

    with pytest.raises(free_sources.FreeSourceError, match="full page.*incomplete"):
        _capture_splits(database, data_dir, _split_body(rows[1:]), 7)
    con = duckdb.connect(str(database), read_only=True)
    try:
        status = con.execute(
            "SELECT status FROM free_splits WHERE ticker='S0'"
        ).fetchone()[0]
    finally:
        con.close()
    assert status == "active"


def test_out_of_window_split_is_never_marked_pending():
    con = duckdb.connect()
    try:
        free_sources.load_splits(con, SPLIT_BODY, fetched_at=FETCHED_AFTER)
        result = free_sources.reconcile_splits(
            con, observed=set(), start=date(2026, 1, 6), through=date(2026, 1, 7),
            fetched_at=FETCHED_AFTER + timedelta(days=1), source_sha256="c" * 64,
        )
        status = con.execute("SELECT status FROM free_splits").fetchone()[0]
    finally:
        con.close()

    assert result == {"pending": 0, "withdrawn": 0, "alarm": None}
    assert status == "active"


def test_split_cursor_clamps_future_observation_and_overlaps_thirty_days(tmp_path):
    database = tmp_path / "free.duckdb"
    con = duckdb.connect(str(database))
    try:
        free_sources.init_schema(con)
        con.execute(
            """INSERT INTO free_splits
            (ticker,ex_date,split_from,split_to,fetched_at,source_sha256)
            VALUES ('XYZ','2026-02-01',1,2,'2026-01-01',?)""",
            ["b" * 64],
        )
    finally:
        con.close()

    assert capture._split_start(database, date(2026, 1, 6)) == date(2025, 12, 7)


def test_split_parser_rejects_invalid_ratios():
    body = SPLIT_BODY.replace(b'"split_to":4', b'"split_to":0')
    with pytest.raises(free_sources.FreeSourceError, match="split row"):
        free_sources.parse_massive_splits(body)


def test_split_cursor_that_returns_to_an_earlier_page_fails_closed(tmp_path):
    database, data_dir = tmp_path / "free.duckdb", tmp_path / "raw"
    first = capture._split_url(capture._split_start(database, date(2026, 1, 6)))

    with pytest.raises(free_sources.FreeSourceError, match="repeats a page"):
        _capture_splits(
            database, data_dir, _split_body(_five_splits(), next_url=first), 6, max_pages=3
        )


def test_split_page_limit_is_capped(tmp_path):
    with pytest.raises(free_sources.FreeSourceError, match="between 1 and 10"):
        _capture_splits(
            tmp_path / "free.duckdb", tmp_path / "raw", _split_body([]), 6,
            max_pages=capture.MASSIVE_SPLIT_PAGE_CAP + 1,
        )


RECORDED = json.loads((contracts.FIXTURES_DIR / "manifest.json").read_text())["splits"]
RECORDED_PAGES = [
    (contracts.FIXTURES_DIR / page["file"]).read_bytes() for page in RECORDED["pages"]
]


class ChainSession:
    """Serve the recorded 2026-10-18 chain by next_url; its last cursor ends the chain."""

    def __init__(self):
        self.urls = []
        self.links = {
            json.loads(body)["next_url"]: (
                RECORDED_PAGES[index + 1] if index + 1 < len(RECORDED_PAGES) else _split_body([])
            )
            for index, body in enumerate(RECORDED_PAGES)
        }

    def get(self, url, **_kwargs):
        self.urls.append(url)
        return Response(self.links.get(url, RECORDED_PAGES[0]))


def _capture_chain(tmp_path, session, **kwargs):
    return capture.capture_massive_splits(
        database=tmp_path / "free.duckdb", data_dir=tmp_path / "raw", api_key="fixture-key",
        session=session, now=lambda: datetime(2026, 10, 18, 19, 49, tzinfo=timezone.utc),
        rate_limit=lambda: None, **kwargs,
    )


def test_recorded_split_chain_longer_than_two_pages_is_followed_to_the_end(tmp_path):
    session = ChainSession()

    result = _capture_chain(tmp_path, session)
    con = duckdb.connect(str(tmp_path / "free.duckdb"), read_only=True)
    try:
        stored = con.execute(
            "SELECT ticker, split_from, split_to FROM free_splits WHERE ticker='AGBA'"
        ).fetchall()
        count = con.execute("SELECT COUNT(*) FROM free_splits").fetchone()[0]
    finally:
        con.close()

    assert result["status"] == "complete"
    assert len(session.urls) == RECORDED["chain_length_lower_bound"] == 3
    assert session.urls[1:] == [json.loads(page)["next_url"] for page in RECORDED_PAGES]
    assert count == sum(page["rows"] for page in RECORDED["pages"])
    assert stored == [("AGBA", 1.0, 1.9365)]


def test_recorded_split_chain_stops_at_the_requested_page_bound(tmp_path):
    with pytest.raises(free_sources.FreeSourceError, match="exceeded the 2-page bound"):
        _capture_chain(tmp_path, ChainSession(), max_pages=2)


class _DailyAndSplitsSession:
    def __init__(self, split_body=SPLIT_BODY, *, split_status=200):
        self.urls: list[str] = []
        self.split_body = split_body
        self.split_status = split_status

    def get(self, url, **_kwargs):
        self.urls.append(url)
        if "/v3/reference/splits" in url:
            return Response(self.split_body, status_code=self.split_status)
        requested = date.fromisoformat(url.rsplit("/", 1)[-1])
        return Response(_bar_body("XYZ", requested), status_code=200)


def test_massive_daily_with_splits_refreshes_splits_on_capture_and_up_to_date(
    tmp_path, monkeypatch,
):
    database, data_dir = tmp_path / "free.duckdb", tmp_path / "raw"
    day = date(2026, 1, 5)
    monkeypatch.setattr(capture, "massive_window", lambda _now: (day, day))
    def now():
        return datetime(2026, 1, 6, 7, 10, tzinfo=timezone.utc)
    reservations: list[str] = []
    session = _DailyAndSplitsSession()

    first = capture.capture_massive_daily(
        database=database, data_dir=data_dir, api_key="fixture-key",
        session=session, now=now, rate_limit=lambda: reservations.append("slot"),
        include_splits=True,
    )
    assert first["status"] == "complete"
    assert first["fetched_sessions"] == 1
    assert first["splits"]["status"] == "complete"
    assert first["splits"]["pages"][0]["inserted"] == 1
    assert len(reservations) == 2

    # When daily bars are already up to date, splits still refresh on the daily run.
    second = capture.capture_massive_daily(
        database=database, data_dir=data_dir, api_key="fixture-key",
        session=session, now=now, rate_limit=lambda: reservations.append("slot"),
        include_splits=True,
    )
    assert second["status"] == "up_to_date"
    assert second["splits"]["status"] == "complete"
    assert len(reservations) == 3

    con = duckdb.connect(str(database), read_only=True)
    try:
        rows = con.execute("SELECT ticker, ex_date, split_from, split_to FROM free_splits").fetchall()
    finally:
        con.close()
    assert rows == [("XYZ", date(2026, 1, 5), 1.0, 4.0)]


def test_massive_daily_cli_wires_non_fatal_split_refresh(tmp_path, monkeypatch, capsys):
    database, data_dir = tmp_path / "free.duckdb", tmp_path / "raw"
    day = date(2026, 1, 5)
    monkeypatch.setattr(capture, "massive_window", lambda _now: (day, day))
    monkeypatch.setattr(capture, "_load_massive_key", lambda: "fixture-key")
    monkeypatch.setattr(
        free_sources, "wait_for_massive_rate_limit", lambda **_kwargs: 0.0,
    )
    session = _DailyAndSplitsSession(split_body=_split_body([]), split_status=429)
    orig_daily = capture.capture_massive_daily

    def patched_daily(**kwargs):
        return orig_daily(
            **kwargs, session=session,
            now=lambda: datetime(2026, 1, 6, 7, 10, tzinfo=timezone.utc),
            rate_limit=lambda: None,
        )

    monkeypatch.setattr(capture, "capture_massive_daily", patched_daily)

    rc = capture.main([
        "massive", "--daily",
        "--database", str(database),
        "--data-dir", str(data_dir),
    ])
    output = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert output["status"] == "complete"
    assert output["fetched_sessions"] == 1
    assert output["splits"]["status"] == "failed"
    assert "HTTP 429" in output["splits"]["reason"]

