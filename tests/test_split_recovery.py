"""A name that splits keeps getting bars, and no false price jump enters the store.

Shapes taken from the 2026-12-22 snapshot: QID and BITO (never readmitted after a
split), CRDU and CWVX (a false 9x jump 90 days before the split), SITM (a real 10%
fall on the split day), SSG (a real 37% fall after the last stored bar).
"""
from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pytest

from engine import actions, collect
from engine.lib import db
from engine.lib.data_quality import session_schedule
from sim.schema import init_sim_schema
from tests.conftest import insert_bars

DAYS = [d.date() for d in session_schedule(2026).index if date(2026, 3, 2) <= d.date() <= date(2026, 12, 18)]
EX = date(2026, 11, 19)
PRE = [d for d in DAYS if d < EX]
POST = [d for d in DAYS if d >= EX]


def frame(closes: dict[date, float], ticker="QQ", volume=2_000_000) -> pd.DataFrame:
    return pd.DataFrame([{
        "ticker": ticker, "date": d, "open": c, "high": c * 1.01, "low": c * 0.99,
        "close": c, "volume": volume, "source": "yfinance",
        "fetched_at": datetime(2026, 12, 20, 2, 0),
    } for d, c in closes.items()])


def raw(f: pd.DataFrame) -> pd.DataFrame:
    return f[["date", "open", "high", "low", "close", "volume"]].set_index("date").rename(
        columns=str.title).rename_axis("Date")


def seed(con, *, ratio, outcome="skipped_no_bars", liquid=False, stored_to=None, fetched="2026-12-20"):
    """Old-scale history up to the split; the source now shows it divided by `ratio`."""
    db.init_schema(con)
    db.init_actions_schema(con)
    con.execute("INSERT INTO universe (ticker,yf_ticker,active,liquid,backfill_done) "
                "VALUES ('QQ','QQ',true,?,true)", [liquid])
    stored = [d for d in PRE if stored_to is None or d <= stored_to]
    insert_bars(con, "QQ", stored, open_=20.0, close=20.0, volume=2_000_000)
    con.execute("UPDATE prices SET fetched_at = CAST(date AS TIMESTAMP) + INTERVAL 22 HOUR")
    con.execute("INSERT INTO corporate_actions VALUES ('QQ',?,'split',?,'yfinance',now())", [EX, ratio])
    con.execute("INSERT INTO split_adjustments VALUES ('QQ',?,?,?,NULL,NULL,0,now())", [EX, ratio, outcome])
    con.execute("INSERT INTO actions_fetch_log (ticker,fetched_on,n_splits,n_dividends,status) "
                "VALUES ('QQ',?,1,0,'ok')", [fetched])


@pytest.fixture
def weekly(tmp_path, monkeypatch):
    """Run the weekly refresh on a seeded store against a source that shows one flat scale."""
    path = tmp_path / "m.duckdb"

    def run(setup, *, close=80.0, splits=None):
        con = db.connect(path)
        setup(con)
        con.close()
        monkeypatch.setattr(collect, "_download", lambda _t, *, period, start: raw(frame(
            {d: close for d in DAYS if not start or d >= date.fromisoformat(start)})))
        monkeypatch.setattr(actions, "_fetch_actions", lambda _y: pd.DataFrame(
            {"Stock Splits": list((splits or {}).values())}, index=pd.to_datetime(list(splits or {}))))
        monkeypatch.setattr(collect.time, "sleep", lambda _: None)
        monkeypatch.setattr(collect, "_prefilter_non_liquid_with_free_sources", lambda _p, m: (m, 0))
        result = collect.mode_refresh_liquid(path, None, False)
        return result, db.connect(path, read_only=True)

    return run


def jumps(con) -> list[date]:
    closes = con.execute("SELECT date, close FROM prices WHERE ticker='QQ' ORDER BY date").fetchall()
    return [d for (_, a), (d, b) in zip(closes, closes[1:], strict=False) if not 0.5 < b / a < 2]


@pytest.mark.parametrize("recorded", [True, False])
def test_weekly_refresh_readmits_a_name_that_split(weekly, recorded):
    """`recorded=False` is WULX: it was demoted, so no nightly fetch ever learned of its split."""
    def setup(con):
        seed(con, ratio=0.25)
        if not recorded:
            con.execute("DELETE FROM corporate_actions")
            con.execute("DELETE FROM split_adjustments")

    (_requested, failed, summary), con = weekly(setup, splits={EX: 0.25})
    assert failed == 0
    assert summary["admitted"] == ["QQ"]
    assert con.execute("SELECT MAX(date) FROM prices").fetchone()[0] == DAYS[-1]
    assert jumps(con) == []
    # The restated history settles the split: later runs must not restate it again.
    assert con.execute("SELECT outcome FROM split_adjustments").fetchall() == (
        [("superseded_by_refetch",)] if recorded else [])
    con.close()


def test_weekly_refresh_still_refuses_a_scale_change_with_no_split(weekly):
    def setup(con):
        seed(con, ratio=0.25)
        con.execute("DELETE FROM corporate_actions")

    (_requested, failed, _summary), con = weekly(setup)
    assert failed == 1
    assert con.execute("SELECT DISTINCT close FROM prices").fetchall() == [(20.0,)]
    con.close()


@pytest.mark.parametrize("exposure", ["position", "order"])
def test_weekly_recovery_never_rewrites_a_name_a_book_is_exposed_to(weekly, exposure):
    def setup(con):
        seed(con, ratio=0.25)
        init_sim_schema(con)
        con.execute("INSERT INTO portfolios (id,name,strategy,created,active,cash) "
                    "VALUES ('b','b','x',?,TRUE,1000)", [DAYS[0]])
        if exposure == "position":
            con.execute("INSERT INTO sim_positions (portfolio_id,ticker,qty,avg_cost) VALUES ('b','QQ',10,20)")
        else:
            con.execute("INSERT INTO sim_orders (id,portfolio_id,ticker,side,qty,signal_date,status) "
                        "VALUES (1,'b','QQ','buy',10,?,'pending')", [PRE[-1]])

    _result, con = weekly(setup, splits={EX: 0.25})
    assert con.execute("SELECT DISTINCT close FROM prices WHERE date < ?", [EX]).fetchall() == [(20.0,)]
    con.close()


@pytest.mark.parametrize("edge_move", [1.0, 1.13])
def test_a_partial_restatement_far_before_the_split_is_held(con, edge_move):
    """CRDU: 8x the stored scale, plus a real 13% move, is not split-sized; the jump went in."""
    seed(con, ratio=0.125)
    start = PRE[-60]
    con.execute("UPDATE prices SET open=open/?, high=high/?, low=low/?, close=close/? WHERE date<?",
                [edge_move] * 4 + [start])
    partial = frame({d: 160.0 for d in DAYS if d >= start})
    assert db.upsert_prices(con, partial) == 0
    assert jumps(con) == []


def test_the_ex_date_nightly_overlap_is_still_admitted(con):
    """The five-session pull just before an ex-date is the reconciler's designed input."""
    seed(con, ratio=0.25)
    assert db.upsert_prices(con, frame({d: 80.0 for d in [*PRE[-4:], POST[0]]})) == 5


@pytest.mark.parametrize("sessions_after_ex", [2, 8])
@pytest.mark.parametrize("fetched,admitted", [("2026-12-20", True), ("2026-11-20", False)])
def test_a_real_move_after_a_split_is_released_by_constant_scale_history(
        con, fetched, admitted, sessions_after_ex):
    """SSG: every shared bar differs by the split ratio alone, so a later -37% day is a market move."""
    seed(con, ratio=0.5, fetched=fetched)
    fall = POST[sessions_after_ex]
    full = {d: 40.0 if d < fall else 25.0 for d in DAYS}
    assert (db.upsert_prices(con, frame(full)) > 0) is admitted


def test_a_move_beside_a_split_the_source_has_not_restated_is_held(con):
    seed(con, ratio=0.5)
    full = {d: 20.0 if d < EX else 40.0 if d < POST[2] else 25.0 for d in DAYS}
    assert db.upsert_prices(con, frame(full)) == 0


def test_an_unrecorded_scale_change_is_still_held(con):
    seed(con, ratio=0.5)
    con.execute("DELETE FROM corporate_actions")
    fall = POST[8]
    assert db.upsert_prices(con, frame({d: 40.0 if d < fall else 25.0 for d in DAYS})) == 0


def test_a_split_day_with_a_large_move_keeps_collecting_and_is_restated(con, monkeypatch):
    """SITM: 3-for-1 with a 10% fall. The observed 3.33 misses the 8% band, but the source proves it."""
    from engine import repair_integrity as repair

    seed(con, ratio=3.0, outcome="skipped_sanity", liquid=True)
    first = POST[0]
    insert_bars(con, "QQ", [first], open_=6.0, close=6.0, volume=6_000_000)
    con.execute("UPDATE prices SET fetched_at='2026-11-19 22:30' WHERE date=?", [first])
    db.append_price_observations(
        con, frame({d: 20 / 3 if d < EX else 6.0 for d in [*PRE[-20:], *POST[:3]]}).to_dict("records"),
        reason="basis_unverified", batch_id="held", recorded_at=datetime(2026, 11, 23, 22, 30))
    start = collect.basis_recovery_starts(con, ["QQ"])["QQ"]
    assert start == first
    source = {d: 20 / 3 if d < EX else 6.0 for d in DAYS}
    assert db.upsert_prices(con, frame({d: c for d, c in source.items() if d >= start})) > 0

    monkeypatch.setattr(repair, "source_closes", lambda *_a: source)
    monkeypatch.setattr(actions, "datetime", type("Clock", (datetime,), {
        "now": classmethod(lambda cls, tz=None: datetime(2026, 12, 18, 23, tzinfo=tz))}))
    assert actions._retry_no_bars_splits(con)["applied"] == 1
    assert con.execute("SELECT DISTINCT round(close, 4) FROM prices WHERE date < ?",
                       [EX]).fetchall() == [(6.6667,)]
    assert con.execute("SELECT outcome FROM split_adjustments").fetchone()[0] == "applied"
