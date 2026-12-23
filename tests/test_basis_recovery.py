"""Replay the retained XP gap through nightly and exact-label collection."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from engine import collect
from engine.lib import db
from server import p15_incremental_collect as incremental

CASE = json.loads(Path(__file__).with_name("fixtures").joinpath(
    "basis_recovery_xp.json").read_text())
DATES = [date.fromisoformat(d) for d in CASE["obligation_dates"]]


def seed(database, *, actions=True):
    con = db.connect(database)
    db.init_schema(con)
    db.init_actions_schema(con)
    con.execute("INSERT INTO universe (ticker,yf_ticker,active,liquid) "
                "VALUES ('XP','XP',true,true)")
    for row in CASE["stored"]:
        fields = list(row)
        con.execute(f"INSERT INTO prices ({','.join(fields)}) VALUES "
                    f"({','.join('?' for _ in fields)})", list(row.values()))
    if actions:
        con.execute("INSERT INTO actions_fetch_log "
                    "(ticker,fetched_on,n_splits,n_dividends,status) "
                    "VALUES ('XP', '2026-11-12',0,0,'ok')")
    frame = source().loc[lambda f: f.date.isin(DATES)]
    assert db.upsert_prices(con, frame) == 0
    con.close()


def source():
    frame = pd.DataFrame(CASE["incoming"])
    frame["date"] = pd.to_datetime(frame.date).dt.date
    return frame


def raw(frame):
    return frame.drop(columns="ticker").set_index("date").rename(columns={
        "open": "Open", "high": "High", "low": "Low", "close": "Close",
        "volume": "Volume",
    }).rename_axis("Date")


@pytest.mark.parametrize("actions", [True, False])
def test_incremental_held_name_fetches_twenty_prior_sessions(tmp_path, monkeypatch, actions):
    database = tmp_path / "market.duckdb"
    seed(database, actions=actions)
    calls = []

    def download(tickers, *, period, start):
        # Opening a separate reader proves no writer lease spans the fetch.
        con = db.connect(database, read_only=True, wait_s=0)
        con.close()
        calls.append((tickers, period, start))
        frame = source()
        return raw(frame if start else frame.loc[frame.date.isin(DATES)])

    monkeypatch.setattr(collect, "_download", download)
    monkeypatch.setattr(collect.time, "sleep", lambda _: None)
    assert collect.mode_incremental(database, force=True, limit=1) == (1, 0 if actions else 1)
    assert calls == [(["XP"], None, CASE["context_start"])]
    if actions:
        con = db.connect(database, read_only=True)
        assert con.execute("SELECT count(*) FROM prices WHERE ticker='XP' "
                           "AND date BETWEEN '2026-10-26' AND '2026-10-30'").fetchone() == (5,)
        con.close()


@pytest.mark.parametrize("actions,revision", [(True, False), (False, False), (True, True)])
def test_exact_obligations_recover_once_and_keep_the_fetch_limit(
    tmp_path, monkeypatch, actions, revision,
):
    database = tmp_path / "market.duckdb"
    seed(database, actions=actions)
    monkeypatch.setattr(collect, "mode_incremental", lambda *a, **k: (1, 0))
    monkeypatch.setattr(collect, "write_meta", lambda *a: None)
    obligations = [{"ticker": "XP", "provider_ticker": "XP", "market_date": d}
                   for d in DATES]
    obligations += [{"ticker": f"OTHER{i}", "provider_ticker": f"OTHER{i}",
                     "market_date": DATES[0]} for i in range(20)]
    monkeypatch.setattr(incremental.p15_price_fetch_attempts, "open_label_obligations",
                        lambda *a, **k: obligations)
    monkeypatch.setattr(db, "latest_operational_market_date", lambda _: date(2026, 11, 12))
    calls = []

    def history(provider, start, end):
        con = db.connect(database, read_only=True, wait_s=0)
        con.close()
        calls.append((provider, start, end))
        frame = source()
        if revision:
            frame.loc[frame.date < DATES[0], ["open", "high", "low", "close"]] *= 2
        if provider != "XP":
            raise incremental.YFPricesMissingError(provider, "exact", "No data found, symbol may be delisted")
        return raw(frame.loc[(frame.date >= start) & (frame.date < end)])

    result = incremental.run(database, now=datetime(2026, 11, 13, tzinfo=timezone.utc),
                             history=history, sleep=lambda _: None)
    assert calls[0] == ("XP", date.fromisoformat(CASE["context_start"]), date(2026, 11, 13))
    assert len(calls) == incremental.MAX_OPEN_LABEL_FETCHES
    assert sum(start == date.fromisoformat(CASE["context_start"])
               for _, start, _ in calls) == 1
    assert result["open_label_failed"] == (0 if actions and not revision else 1)
    assert result["open_label_deferred"] == 6
    # The context fetch never substitutes for a date-specific fetch or missing receipt;
    # a ticker whose exact fetch still fails yields remaining slots to other tickers.
    if actions and not revision:
        assert [call[1] for call in calls[1:6]] == DATES
    else:
        assert calls[1][:2] == ("XP", DATES[0])
        assert calls[2][0] == "OTHER0"
    assert all((end - start).days == 1 for _, start, end in calls[1:])


def test_basis_recovery_caps_ancient_backfill_rejects_and_isolates_held_batches(tmp_path, monkeypatch):
    """An unrelated ticker's 1993 backfill reject never enters nightly incremental
    recovery and never drags another held ticker back in time."""
    database = tmp_path / "market.duckdb"
    seed(database, actions=True)
    con = db.connect(database)
    con.execute("INSERT INTO universe (ticker,yf_ticker,active,liquid) VALUES "
                "('FOSL','FOSL',true,true), ('OTHER','OTHER',true,true)")
    # FOSL has an ancient 1993 backfill reject plus an already-stored recent bar.
    con.execute(
        "INSERT INTO prices (ticker,date,open,high,low,close,volume,fetched_at) "
        "VALUES ('FOSL','2026-10-23',10,11,9,10.5,1000,TIMESTAMP '2026-10-23 22:30'), "
        "('OTHER','2026-10-23',20,21,19,20.5,1000,TIMESTAMP '2026-10-23 22:30')"
    )
    db.append_price_observations(
        con,
        [{"ticker": "FOSL", "date": date(1993, 4, 8), "open": 10., "high": 11.,
          "low": 9., "close": 10.5, "volume": 1000}],
        reason="basis_unverified", batch_id="old-bf",
        recorded_at=datetime(2026, 10, 24, tzinfo=timezone.utc),
    )
    # OTHER has a distinct recent reject on 2026-10-30 (different start date from XP's 2026-10-26).
    db.append_price_observations(
        con,
        [{"ticker": "OTHER", "date": date(2026, 10, 30), "open": 40., "high": 42.,
          "low": 38., "close": 41., "volume": 1000}],
        reason="basis_unverified", batch_id="other-held",
        recorded_at=datetime(2026, 10, 31, tzinfo=timezone.utc),
    )
    starts = collect.basis_recovery_starts(con, ["FOSL", "OTHER", "XP"])
    con.close()

    # Ancient 1993 reject is ignored (> BASIS_RECOVERY_MAX_DAYS before store_latest).
    assert "FOSL" not in starts
    assert starts["XP"] == date.fromisoformat(CASE["context_start"])
    assert starts["OTHER"] == date(2026, 10, 23)
    assert starts["XP"] != starts["OTHER"]

    calls = []

    def download(tickers, *, period, start):
        calls.append((sorted(tickers), period, start))
        return pd.DataFrame()

    monkeypatch.setattr(collect, "_download", download)
    monkeypatch.setattr(collect, "outage_start", lambda _con, _today: None)  # fixed past dates
    monkeypatch.setattr(collect.time, "sleep", lambda _: None)
    collect.mode_incremental(database, force=True)
    # FOSL runs as ordinary 5d; XP and OTHER run in separate start-date buckets.
    assert (["FOSL"], "5d", None) in calls
    assert (["XP"], None, CASE["context_start"]) in calls
    assert (["OTHER"], None, "2026-10-23") in calls


def test_basis_recovery_unapplied_split_starts_at_ex_date_and_clears_after_apply(tmp_path):
    """SNDK deadlock shape: an unapplied split inside the reject range with no post-ex
    bars starts recovery at ex_date; once applied, pre-ex rejects are superseded."""
    database = tmp_path / "market.duckdb"
    con = db.connect(database)
    db.init_schema(con)
    db.init_actions_schema(con)
    con.execute(
        "INSERT INTO prices (ticker,date,open,high,low,close,volume,fetched_at) VALUES "
        "('SNDK','2026-11-18',800,810,790,800,1000,TIMESTAMP '2026-11-18 22:30'), "
        "('SNDK','2026-11-19',100,101,99,100,8000,TIMESTAMP '2026-11-23 22:30')"
    )
    con.execute(
        "INSERT INTO corporate_actions VALUES ('SNDK','2026-11-20','split',8.0,'yfinance',now())"
    )
    con.execute(
        "INSERT INTO split_adjustments VALUES "
        "('SNDK','2026-11-20',8.0,'skipped_no_bars',NULL,NULL,0,now())"
    )
    rec = datetime(2026, 11, 24, tzinfo=timezone.utc)
    db.append_price_observations(
        con,
        [
            {"ticker": "SNDK", "date": date(2026, 11, 18), "open": 100., "high": 101.,
             "low": 99., "close": 100., "volume": 8000},
            {"ticker": "SNDK", "date": date(2026, 11, 20), "open": 95., "high": 98.,
             "low": 94., "close": 96., "volume": 8000},
        ],
        reason="basis_unverified", batch_id="sndk-hold", recorded_at=rec,
    )
    assert collect.basis_recovery_starts(con, ["SNDK"]) == {"SNDK": date(2026, 11, 20)}

    # Once post-ex bars land and split_adjustments is applied after recorded_at,
    # SNDK leaves the held set cleanly.
    post = pd.DataFrame([{
        "ticker": "SNDK", "date": date(2026, 11, 20), "open": 95., "high": 98.,
        "low": 94., "close": 96., "volume": 8000,
        "fetched_at": datetime(2026, 11, 25, 22, 30, tzinfo=timezone.utc),
    }])
    assert db.upsert_prices(con, post) == 1
    con.execute(
        "UPDATE split_adjustments SET outcome='applied', applied_at=? WHERE ticker='SNDK'",
        [datetime(2026, 11, 25, 23, 0)],
    )
    assert collect.basis_recovery_starts(con, ["SNDK"]) == {}
    con.close()
