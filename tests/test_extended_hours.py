"""Synthetic tests for the extended-hours data and session-frame prototype."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from engine import extended_hours as eh


def _raw(times: list[str], ticker: str = "AAA") -> pd.DataFrame:
    index = pd.DatetimeIndex(times, tz="America/New_York", name="Datetime")
    sub = pd.DataFrame(
        {
            "Open": [100.0] * len(times),
            "High": [101.0] * len(times),
            "Low": [99.0] * len(times),
            "Close": [100.5] * len(times),
            "Volume": [1_000] * len(times),
        },
        index=index,
    )
    return pd.concat({ticker: sub}, axis=1)


def _universe(*tickers: str) -> eh.Universe:
    ordered = tuple(dict.fromkeys(tickers))
    return eh.Universe(
        benchmarks=("SPY",),
        etfs=(),
        large_caps=ordered,
        tickers=ordered,
        yf_by_ticker={ticker: ticker for ticker in ordered},
        snapshot_date="2026-12-04",
        sha256="test",
    )


def test_classify_session_includes_dst_early_close_and_overnight():
    assert eh.classify_session("2026-12-07 14:30:00+00:00") == "regular"  # 09:30 EST
    assert eh.classify_session("2026-03-09 13:30:00+00:00") == "regular"  # 09:30 EDT
    assert eh.classify_session("2026-03-09 13:29:00+00:00") == "premarket"
    assert eh.classify_session("2026-11-27 17:59:00+00:00") == "regular"  # early-close day
    assert eh.classify_session("2026-11-27 18:00:00+00:00") == "afterhours"
    assert eh.classify_session("2026-12-08 01:00:00+00:00") == "overnight"  # 20:00 ET
    assert eh.classify_session("2026-12-06 15:00:00+00:00") == "unsupported_calendar"  # Sunday


def test_available_at_never_precedes_bar_end_and_incomplete_bars_are_dropped():
    now = pd.Timestamp("2026-12-07 14:30:30+00:00")
    raw = _raw(["2026-12-07 09:29", "2026-12-07 09:30"])
    frame = eh._prepare_bars(raw, {"AAA": "AAA"}, "1m", now)

    assert len(frame) == 1
    assert frame.iloc[0]["ts_utc"] == pd.Timestamp("2026-12-07 14:29:00")
    assert (frame["available_at"] > frame["ts_utc"]).all()


def test_live_frame_cutoff_is_0830_new_york_and_as_of_filters_both_clocks():
    assert eh.live_frame_cutoff("2026-12-07") == pd.Timestamp("2026-12-07 13:30:00+00:00")
    assert eh.live_frame_cutoff("2026-03-09") == pd.Timestamp("2026-03-09 12:30:00+00:00")


def test_collect_partitions_by_date_and_reports_missing_tickers(tmp_path):
    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_download(tickers, *, interval, period, budget):
        calls.append((interval, tuple(tickers)))
        budget.spend()
        return _raw(["2026-12-07 09:30"], ticker="AAA")

    result = eh.collect(
        now=datetime(2026, 12, 7, 22, tzinfo=timezone.utc),
        universe=_universe("SPY", "AAA", "BBB"),
        store_dir=tmp_path / "store",
        report_dir=tmp_path / "reports",
        request_budget=4,
        download=fake_download,
        sleep_s=0,
    )

    assert result["dates_written"] == ["2026-12-07"]
    assert calls == [("1m", ("SPY", "AAA", "BBB")), ("5m", ("SPY", "AAA", "BBB"))]
    parquet = tmp_path / "store" / "2026-12-07.parquet"
    manifest_path = tmp_path / "reports" / "2026-12-07.json"
    assert parquet.exists() and manifest_path.exists()

    frame = eh.load_session_frame("2026-12-07", store_dir=tmp_path / "store")
    assert list(frame.columns) == list(eh.FRAME_COLUMNS)
    assert set(frame["ticker"]) == {"AAA"}
    assert (frame["available_at"] > frame["ts_utc"]).all()
    assert (frame["fetched_at"] == pd.Timestamp("2026-12-07 22:00:00+00:00")).all()
    assert eh.load_session_frame(
        "2026-12-07", store_dir=tmp_path / "store", as_of="live"
    ).empty

    manifest = json.loads(manifest_path.read_text())
    assert manifest["missing"]["1m"] == ["SPY", "BBB"]
    assert manifest["missing"]["5m"] == ["SPY", "BBB"]
    assert manifest["coverage"]["AAA"]["1m"]["regular"] == 1
    assert manifest["session_support"]["overnight"] == "unsupported_source_window"
    assert manifest["session_support"]["unsupported_calendar"] == "unsupported_calendar"


def test_overnight_gap_is_derived_from_adjacent_closes(monkeypatch):
    previous = pd.DataFrame({
        "ticker": ["AAA"], "ts_utc": [pd.Timestamp("2026-12-04 20:59:00+00:00")],
        "session": ["regular"], "open": [99.0], "high": [101.0], "low": [98.0],
        "close": [100.0], "volume": [1000], "source": ["yfinance:1m"],
        "fetched_at": [pd.Timestamp("2026-12-07 10:00:00+00:00")],
        "available_at": [pd.Timestamp("2026-12-04 21:00:00+00:00")],
    })
    current = pd.DataFrame({
        "ticker": ["AAA"], "ts_utc": [pd.Timestamp("2026-12-07 09:00:00+00:00")],
        "session": ["premarket"], "open": [102.0], "high": [103.0], "low": [101.0],
        "close": [102.5], "volume": [100], "source": ["yfinance:1m"],
        "fetched_at": [pd.Timestamp("2026-12-07 10:00:00+00:00")],
        "available_at": [pd.Timestamp("2026-12-07 09:01:00+00:00")],
    })
    monkeypatch.setattr(
        eh, "load_session_frame",
        lambda day, **_kwargs: previous if str(day) == "2026-12-04" else current,
    )

    gap = eh.overnight_gap("2026-12-07")

    row = gap.iloc[0]
    assert row["ticker"] == "AAA"
    assert row["previous_session"] == pd.Timestamp("2026-12-04").date()
    assert row["previous_close"] == 100.0
    assert row["next_session"] == pd.Timestamp("2026-12-07").date()
    assert row["next_open"] == 102.0
    assert row["gap"] == pytest.approx(0.02)


def test_load_session_frame_is_empty_when_the_date_was_not_captured(tmp_path):
    frame = eh.load_session_frame("2026-12-08", store_dir=tmp_path)
    assert frame.empty
    assert list(frame.columns) == list(eh.FRAME_COLUMNS)


def test_universe_selection_uses_latest_large_cap_and_liquid_etf(tmp_path):
    import duckdb

    path = tmp_path / "snapshot.duckdb"
    con = duckdb.connect(path)
    con.execute(
        "CREATE TABLE universe (ticker VARCHAR, yf_ticker VARCHAR, etf BOOLEAN, "
        "active BOOLEAN, liquid BOOLEAN)"
    )
    con.execute("CREATE TABLE prices (ticker VARCHAR, date DATE, close DOUBLE, volume BIGINT)")
    con.execute(
        "CREATE TABLE fundamentals (ticker VARCHAR, as_of DATE, market_cap DOUBLE, "
        "fetched_at TIMESTAMP)"
    )
    rows = [
        ("SPY", True, True), ("ETF1", True, True), ("BIG", False, True),
        ("SMALL", False, True), ("ILLIQ", True, False),
    ]
    for ticker, is_etf, liquid in rows:
        con.execute(
            "INSERT INTO universe VALUES (?, ?, ?, TRUE, ?)",
            [ticker, ticker, is_etf, liquid],
        )
        for day in range(1, 6):
            con.execute(
                "INSERT INTO prices VALUES (?, ?, 100, 1000)",
                [ticker, f"2026-12-{day:02d}"],
            )
    con.execute("INSERT INTO fundamentals VALUES ('BIG', '2026-12-01', 50000000000, NULL)")
    con.execute("INSERT INTO fundamentals VALUES ('SMALL', '2026-12-01', 1000000000, NULL)")
    con.close()

    universe = eh.build_universe(path)

    assert universe.tickers[:4] == ("SPY", "QQQ", "IWM", "DIA")
    assert "ETF1" in universe.tickers
    assert "BIG" in universe.tickers
    assert "SMALL" not in universe.tickers
    assert "ILLIQ" not in universe.tickers
    assert Path(path).exists()
