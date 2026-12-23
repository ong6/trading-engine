"""Known-answer cases for the paper books' money path. Each docstring says why the asserted
value is right; numbers in brackets are the real event the case is modelled on."""
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from engine.lib import db
from sim import league, nyse, portfolio
from tests.conftest import insert_bars


def nyse_days(end, n):
    out, d = [], end
    while len(out) < n:
        if nyse.is_session(d):
            out.append(d)
        d -= timedelta(days=1)
    return out[::-1]


def night(day):
    """The nightly collect: 22:30 UTC on the session's own New York date."""
    return datetime(day.year, day.month, day.day, 22, 30, tzinfo=timezone.utc)


def bar(ticker, day, o, h, lo, c, fetched, volume=1_000_000):
    return dict(ticker=ticker, date=day, open=o, high=h, low=lo, close=c, volume=volume,
                source="yfinance", fetched_at=fetched)


def store(con, rows):
    return db.upsert_prices(con, pd.DataFrame(rows, dtype=object))


def actions_ok(con, ticker, day):
    con.execute("CREATE TABLE IF NOT EXISTS corporate_actions (ticker VARCHAR, ex_date DATE, kind VARCHAR,"
                " value DOUBLE, source VARCHAR, fetched_at TIMESTAMP)")
    con.execute("CREATE TABLE IF NOT EXISTS actions_fetch_log (ticker VARCHAR, fetched_on DATE, status VARCHAR,"
                " n_dividends INTEGER, n_splits INTEGER)")
    con.execute("INSERT INTO actions_fetch_log (ticker,fetched_on,status) VALUES (?,?,'ok')", [ticker, day])


def hold(con, book, ticker, qty, price):
    con.execute("INSERT INTO sim_positions VALUES (?,?,?,?)", [book, ticker, qty, price])


# ---- a real crash is refused, and the book is marked at the pre-crash close ----------------
@pytest.mark.parametrize("split_recorded", [False, True])
def test_crash_is_marked_at_its_own_close_once_the_actions_answer_is_in(
        con, book, monkeypatch, tmp_path, split_recorded):
    """[ABSI 2026-12-15, 10.28 -> 6.855.] Prices are collected first, so the crash is refused.
    A split is often recorded a night late, so the same night's empty answer proves nothing. The
    recheck after the next night's answer admits it: equity at the session's close is
    cash + qty x 6.855. A split the source does report keeps the bar refused."""
    from engine import collect
    day = date(2026, 12, 15)
    days = nyse_days(day, 26)
    store(con, [bar("ABSI", d, 10.28, 10.4, 10.1, 10.28, night(d) + timedelta(days=1)) for d in days[:-1]])
    con.execute("CREATE TABLE universe (ticker VARCHAR, yf_ticker VARCHAR, active BOOLEAN, liquid BOOLEAN)")
    con.execute("INSERT INTO universe VALUES ('ABSI','ABSI',true,true)")
    hold(con, book, "ABSI", 100, 10.28)
    crash = bar("ABSI", day, 7.0, 7.2, 6.7, 6.855, night(day))
    full = [bar("ABSI", d, 10.28, 10.4, 10.1, 10.28, night(day)) for d in days[:-1]] + [crash]
    assert store(con, full[-5:]) == 0
    actions_ok(con, "ABSI", day)
    if split_recorded:
        con.execute("INSERT INTO corporate_actions VALUES ('ABSI',?,'split',3.0,'yfinance',now())", [day])

    class Shared:
        """The recheck opens and closes its own connections; keep the fixture's one alive."""
        def __getattr__(self, name):
            return getattr(con, name)
        def close(self):
            pass
    monkeypatch.setattr(collect.db, "connect", lambda *a, **k: Shared())
    monkeypatch.setattr(collect, "_upsert_batch", lambda _p, f: db.upsert_prices(con, f))
    monkeypatch.setattr(collect, "_download", lambda _t, *, period, start: pd.DataFrame(
        [r for r in full if r["date"].isoformat() >= start]))
    monkeypatch.setattr(collect, "_extract_long", lambda raw, names: (raw, set(names)))
    assert collect.mode_recheck_refused(tmp_path / "unused") == (1, 1)
    actions_ok(con, "ABSI", day + timedelta(days=1))
    assert collect.mode_recheck_refused(tmp_path / "unused") == (1, int(split_recorded))
    mark = portfolio.mark_to_market(con, book, day)
    assert mark["equity"] - portfolio.get_cash(con, book) == pytest.approx(
        1028.0 if split_recorded else 685.5)


# ---- a stored, valid close is ignored because only the open is provisional -----------------
def test_a_provisional_open_does_not_hide_the_admitted_close(con, book):
    """[BWET 2026-10-22, 799.96 -> 895.91.] Ingest admits the bar "for its close" (BUILDLOG
    2026-10-20); the close is inside [low, high]. The mark uses no open, so it must be 895.91."""
    day = date(2026, 10, 22)
    prior = nyse_days(day, 2)[0]
    store(con, [bar("BWET", prior, 790., 815., 786., 799.96, night(day))])
    assert store(con, [bar("BWET", day, 860., 898., 871., 895.91, night(day))]) == 1
    hold(con, book, "BWET", 10, 800.)
    mark = portfolio.mark_to_market(con, book, day)
    assert mark["equity"] - portfolio.get_cash(con, book) == pytest.approx(8959.1)


# ---- a next-open order fills on the wrong session ------------------------------------------
def _provisional_nights(con, book, nights):
    signal, *days = nyse_days(date(2026, 11, 5), nights + 2)
    insert_bars(con, "SPY", [signal, *days])
    store(con, [bar("WGO", signal, 25., 25.5, 24.5, 25., night(days[0]))])
    hold(con, book, "WGO", 10, 25.)
    con.execute("INSERT INTO sim_orders VALUES (1,?,'WGO','sell',10,?,'pending',NULL)", [book, signal])
    for i, day in enumerate(days):
        settled = 25. + i                       # settled opens 25, 26, 27, ...
        if i:                                   # tonight's frame settles last night's bar first
            p = settled - 1
            store(con, [bar("WGO", days[i - 1], p, p + 1, p - 1, p, night(day))])
        store(con, [bar("WGO", day, settled + 2, settled + 1, settled - 1, settled, night(day))]
              if i < nights else [bar("WGO", day, settled, settled + 1, settled - 1, settled, night(day))])
        league.fill_pending(con, day)
    return days


def test_an_order_fills_at_the_first_open_after_its_signal(con, book):
    """[WGO 25.22 -> 28.23.] The rule is "next open". The first session's open is provisional on
    night one and settled on night two, so the price is session one's 25, not session two's 26.
    It is booked on night two: a published ledger day is never reopened."""
    days = _provisional_nights(con, book, 1)
    assert con.execute("SELECT fill_date,open_px FROM sim_fills").fetchall() == [(days[1], 25.)]


def test_a_provisional_open_on_the_last_waiting_night_is_not_a_missing_bar(con, book):
    """Two sessions without a bar, then one whose open settles tomorrow: the stock traded."""
    signal, *days = nyse_days(date(2026, 11, 5), 5)
    insert_bars(con, "SPY", [signal])
    store(con, [bar("WGO", signal, 25., 25.5, 24.5, 25., night(days[0]))])
    hold(con, book, "WGO", 10, 25.)
    con.execute("INSERT INTO sim_orders VALUES (1,?,'WGO','sell',10,?,'pending',NULL)", [book, signal])
    for i, day in enumerate(days):
        insert_bars(con, "SPY", [day])          # a later session would make tonight's bar stale
        if i == 2:
            store(con, [bar("WGO", day, 30., 28., 26., 27., night(day))])
        if i == 3:
            store(con, [bar("WGO", days[2], 27.5, 28., 26., 27., night(day))])
        league.fill_pending(con, day)
    assert con.execute("SELECT fill_date,open_px FROM sim_fills").fetchall() == [(days[3], 27.5)]


def test_three_provisional_nights_do_not_reject_a_fillable_order(con, book):
    """[PACS sell, signal 2026-11-30.] All three sessions traded and two are settled in the store
    by night three. "no_bar" is false: the order was fillable at session one's settled open."""
    _provisional_nights(con, book, 3)
    assert con.execute("SELECT status,reject_reason FROM sim_orders").fetchone() == ("filled", None)


# ---- a refused bar is labelled as if the stock had stopped trading -------------------------
def test_a_label_waits_when_the_missing_bar_was_refused_by_our_own_gate(con):
    """[IOVA 2026-10-22 h5: stored +4.4%, true -32.6%.] price_observation_rejects proves the source
    HAD the final session's bar. "Last available close" is for absent bars, so no label is due yet."""
    from server import agent_evaluation as ev
    days = nyse_days(date(2026, 11, 9), 12)
    label, after = days[:5], days[5:]
    fetched = night(days[-1])
    store(con, [bar("SPY", d, 700., 701., 699., 700., fetched) for d in days])
    store(con, [bar("IOVA", d, 14., 14.8, 13.9, 14.6, fetched) for d in label[:4]])
    db.append_price_observations(con, [bar("IOVA", label[4], 9.6, 9.9, 9.4, 9.56, night(label[4]))],
                                 reason="basis_unverified", batch_id="x", recorded_at=night(label[4]))
    # the gate releases later sessions first; the refused one is still missing
    con.executemany("INSERT INTO prices (ticker,date,open,high,low,close,volume,fetched_at,first_fetched_at)"
                    " VALUES ('IOVA',?,9.5,9.9,9.3,9.6,1000,?,?)",
                    [(d, fetched.replace(tzinfo=None), fetched.replace(tzinfo=None)) for d in after])
    assert ev._label_outcome_when_ready(con, "IOVA", label, fetched + timedelta(hours=1)) is None


# ---- the verifier says "agrees" about a name whose newest session is missing ---------------
def test_a_held_name_missing_the_newest_session_does_not_agree():
    """[IOVA and INTC, 2026-10-30 to 11-04.] The source has the as_of session at -33% and the store
    does not. The price the book is marked at was never compared, so the verdict cannot be "agrees"."""
    from engine import verify_prices as vp
    days = nyse_days(date(2026, 10, 30), 6)
    same = dict(open=14., high=14.5, low=13.8, close=14.2, volume=1000)
    source = {d: dict(same) for d in days[:-1]}
    source[days[-1]] = dict(open=9.6, high=9.9, low=9.4, close=9.56, volume=1000)
    got = vp.compare_bars("IOVA", {d: dict(same) for d in days[:-1]}, source, 10.0, 0.01, days[-1])
    assert got["newest_in_store"] is False and got["store_missing"] == [days[-1].isoformat()]
    assert (got["status"], got["reason"]) == ("not_checked", "newest_session_missing")


# ---- dividends -----------------------------------------------------------------------------
def _bought(con, book, ticker, qty, price, day):
    con.execute("INSERT INTO sim_fills VALUES (1,?,?,'buy',?,?,?,?,0,0)", [book, ticker, qty, day, price, price])
    hold(con, book, ticker, qty, price)
    con.execute("UPDATE portfolios SET cash=cash-? WHERE id=?", [qty * price, book])


def test_a_dividend_row_that_lands_late_is_still_paid(con, book):
    """[INGR ex 2026-10-01, $10.16.] The book held through ex-1, so it is owed qty x dps. The
    docstring says the window "catches a row whenever it lands"; this row landed 28 days later."""
    ex = date(2026, 10, 1)
    _bought(con, book, "INGR", 12, 110., date(2026, 9, 1))
    actions_ok(con, "INGR", ex)
    con.execute("INSERT INTO corporate_actions VALUES ('INGR',?,'dividend',0.83,'yfinance',?)",
                [ex, datetime(2026, 10, 29, 22, 30)])
    assert portfolio.credit_dividends(con, date(2026, 10, 29))["amount"] == pytest.approx(9.96)


# ---- drawdown forgets the starting capital -------------------------------------------------
def test_drawdown_counts_a_loss_on_the_first_trade():
    """1.00 -> 0.50 -> 0.55: the peak is the starting capital, so the drawdown is -50%."""
    import numpy as np

    from farm.stats import inference
    assert inference.max_drawdown_from_returns(np.array([-0.5, 0.1])) == pytest.approx(-0.5)


def test_study_drawdown_and_worst_month_count_the_first_session():
    """June -50%, July +10%, from 1.00 of capital: drawdown -50%, worst month June at -50%."""
    from farm.study import stats
    got = stats.calendar_statistics([date(2024, 6, 3), date(2024, 7, 1)], [-0.5, 0.1], census_n=1,
                                    bootstrap_draws=50)
    assert (got["max_drawdown"], got["worst_month"]) == pytest.approx((-0.5, -0.5))


# ---- the study runner's one-shot holdout can be opened again -------------------------------
def test_a_second_opening_of_the_same_holdout_lease_is_refused(tmp_path, monkeypatch):
    """docs/site/research-process.md: "a second opening is refused ... a mechanical boundary". Same
    spec hash and lease id, only --work-root differs: the second opening must raise."""
    from types import SimpleNamespace

    from farm.research import runner as module
    from farm.research.runner import StudyRunError, StudyRunner
    monkeypatch.setattr(module, "STORE_DIR", tmp_path / "store")
    spec = SimpleNamespace(sha256="0" * 64, document={"evaluation": {"holdout": {
        "lease_id": "lease-1", "marker": "holdout/opened.json"}}})
    def runner(name):
        made = object.__new__(StudyRunner)
        made.resolved, made.work_root = SimpleNamespace(spec=spec), (tmp_path / name).resolve()
        made.work_root.mkdir()
        return made
    runner("first")._open_holdout("a1", tmp_path)
    with pytest.raises(StudyRunError, match="already been opened"):
        runner("second")._open_holdout("a2", tmp_path)


# ---- a held split whose prices were already restated leaves the share count unchanged ------
def test_a_held_split_scales_the_shares_when_the_store_was_already_restated(con, book):
    """2:1 split, ex 2026-11-10, 10 shares bought at 100 before it. The history was re-fetched after
    the ex-date, so every stored close is 50 and the reconciler records noop_restated. A holder has
    20 shares at 50 = 1,000; a split never changes value. No live book has met this yet."""
    from engine import actions
    from engine.lib.db import init_actions_schema
    init_actions_schema(con)
    ex = date(2026, 11, 10)
    days = nyse_days(date(2026, 11, 13), 30)
    refetched = night(days[-1])
    con.executemany("INSERT INTO prices (ticker,date,open,high,low,close,volume,fetched_at,first_fetched_at)"
                    " VALUES ('HELD',?,50,51,49,50,1000,?,?)",
                    [(d, refetched.replace(tzinfo=None), refetched.replace(tzinfo=None)) for d in days])
    _bought(con, book, "HELD", 10, 100., days[5])
    outcome, _, _ = actions.decide_split(con, "HELD", ex, 2.0)
    assert outcome == "noop_restated"
    mark = portfolio.mark_to_market(con, book, days[-1])
    assert mark["equity"] - portfolio.get_cash(con, book) == pytest.approx(1000.)
