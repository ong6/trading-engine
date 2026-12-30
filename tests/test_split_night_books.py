"""The nights around a split: a book is never marked at a new-scale price with old-scale shares.

The whole nightly order runs here (collect, actions, recheck, reconcile) on a file store against
a source that behaves as it did on 2026-11-05 to 12-21: the split record, and the restated
history, arrive the night after the ex-date.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from engine import actions, collect, repair_integrity
from engine.lib import db
from sim import ledger, nyse, portfolio
from sim.schema import init_sim_schema
from tests.conftest import insert_bars

EX = date(2026, 12, 15)
PREV, NEXT = date(2026, 12, 14), date(2026, 12, 16)


def sessions(last: date, count: int) -> list[date]:
    days, day = [], last
    while len(days) < count:
        if nyse.is_session(day):
            days.append(day)
        day -= timedelta(days=1)
    return days[::-1]


HISTORY = sessions(PREV, 30)


class Source:
    """One name at 100 that splits `ratio`:1 on EX and moves by `move` the same day."""

    def __init__(self, ratio: float | None, move: float, *, late: int, blank: date | None = None):
        self.ratio, self.move, self.known, self.blank = ratio, move, [EX, NEXT][late], blank

    def close(self, day: date, today: date) -> float:
        if day >= EX:
            return 100.0 * self.move / (self.ratio or 1.0)
        return 100.0 / (self.ratio if self.ratio and today >= self.known else 1.0)

    def download(self, tickers, *, period=None, start=None, **_):
        today = Clock.today
        first = date.fromisoformat(start) if start else (
            HISTORY[0] if period == "max" else sessions(today, 5)[0])
        days = [d for d in [*HISTORY, EX, NEXT] if first <= d <= today]
        closes = [self.close(d, today) for d in days]
        settled = [None if d == self.blank else c for d, c in zip(days, closes, strict=True)]
        frame = pd.DataFrame({"Open": closes, "High": closes, "Low": closes, "Close": settled,
                              "Volume": 2_000_000}, index=pd.to_datetime(days).rename("Date"))
        return pd.concat({t: frame for t in tickers}, axis=1)

    def actions(self, _ticker):
        if not self.ratio or Clock.today < self.known:
            return pd.DataFrame()
        return pd.DataFrame({"Stock Splits": [self.ratio]}, index=pd.to_datetime([EX]))


class Clock(datetime):
    today = PREV

    @classmethod
    def now(cls, tz=None):
        return datetime(cls.today.year, cls.today.month, cls.today.day, 22, 30, tzinfo=tz)


@pytest.fixture
def nightly(tmp_path, monkeypatch):
    path = tmp_path / "m.duckdb"
    for module in (collect, actions, repair_integrity, db):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(collect.time, "sleep", lambda _s: None)
    con = db.connect(path)
    db.init_schema(con)
    db.init_actions_schema(con)
    init_sim_schema(con)
    con.execute("INSERT INTO universe (ticker,yf_ticker,active,liquid,backfill_done) "
                "VALUES ('AA','AA',true,true,true)")
    con.execute("INSERT INTO portfolios (id,name,strategy,config,created,active,cash,initial_cash) "
                "VALUES ('b','b','x','{}',?,TRUE,100000,100000)", [HISTORY[0]])
    insert_bars(con, "AA", HISTORY, open_=100.0, close=100.0, volume=2_000_000)
    con.execute("UPDATE prices SET fetched_at=CAST(date AS TIMESTAMP)+INTERVAL 22 HOUR, "
                "first_fetched_at=CAST(date AS TIMESTAMP)+INTERVAL 22 HOUR")
    fill(con, 1, "buy", 100, HISTORY[-3], 100.0)
    con.close()

    def run(source: Source, day: date, only=("collect", "actions", "recheck", "reconcile")):
        Clock.today = day
        monkeypatch.setattr(collect, "_download", source.download)
        monkeypatch.setattr(actions, "_fetch_actions", source.actions)
        stages = {
            "collect": lambda: collect.mode_incremental(path, False),
            "actions": lambda: actions.run_connection_narrowed(
                {"mode": "incremental", "top_n": 0}, db_path=path, meta_path=tmp_path / "meta.json"),
            "recheck": lambda: collect.mode_recheck_refused(path),
            "reconcile": lambda: actions.run_connection_narrowed(
                {"mode": "reconcile"}, db_path=path, meta_path=tmp_path / "meta.json"),
        }
        for stage in only:
            stages[stage]()

    run.connect = lambda: db.connect(path)
    return run


def fill(con, order: int, side: str, qty: float, day: date, px: float, *, signal: date | None = None):
    con.execute("INSERT INTO sim_orders VALUES (?,'b','AA',?,?,?,'filled',NULL)",
                [order, side, qty, signal or day - timedelta(days=1)])
    row = {"order_id": order, "portfolio_id": "b", "ticker": "AA", "side": side, "qty": qty,
           "fill_px": px, "fill_date": day}
    qty = ledger.apply_fill(con, row)
    con.execute("INSERT INTO sim_fills VALUES (?,'b','AA',?,?,?,?,?,0,0)", [order, side, qty, day, px, px])


def equity(con, day: date) -> float:
    return portfolio.mark_to_market(con, "b", day)["equity"]


@pytest.mark.parametrize("late", [0, 1])
@pytest.mark.parametrize("move", [0.9, 0.5])
@pytest.mark.parametrize("ratio", [2.0, 0.1])
def test_a_split_never_marks_a_book_wrong_by_its_ratio(nightly, ratio, move, late):
    source = Source(ratio, move, late=late)
    nightly(source, EX)
    con = nightly.connect()
    truth = 90_000 + 10_000 * move
    # A halving beside a 1:10 still looks like a second, unrecorded split: it waits one night.
    waits = late or (move == 0.5 and ratio == 0.1)
    assert equity(con, EX) == pytest.approx(100_000 if waits else truth)
    con.close()
    nightly(source, NEXT)
    con = nightly.connect()
    assert equity(con, NEXT) == pytest.approx(truth)
    assert con.execute("SELECT qty FROM sim_positions").fetchall() == [(pytest.approx(100 * ratio),)]
    assert con.execute("SELECT outcome FROM split_adjustments").fetchall() == [("applied",)]
    con.close()


@pytest.mark.parametrize("ratio", [2.0, 0.1])
def test_a_close_the_source_leaves_blank_does_not_hold_up_the_split(nightly, ratio):
    """[2026-12-23.] Every name's previous close was blank for hours; the split is still provable."""
    source = Source(ratio, 0.9, late=1, blank=NEXT)
    nightly(source, EX)
    nightly(source, NEXT)
    con = nightly.connect()
    assert con.execute("SELECT MAX(date) FROM prices").fetchone()[0] == EX
    assert con.execute("SELECT outcome FROM split_adjustments").fetchall() == [("applied",)]
    assert equity(con, NEXT) == pytest.approx(99_000)
    con.close()


def test_a_real_crash_waits_one_night_for_the_answer_that_rules_out_a_split(nightly):
    source = Source(None, 0.5, late=0)
    nightly(source, EX)
    con = nightly.connect()
    assert equity(con, EX) == pytest.approx(100_000)
    con.close()
    nightly(source, NEXT)
    con = nightly.connect()
    assert equity(con, NEXT) == pytest.approx(95_000)
    con.close()


@pytest.mark.parametrize("deaths", [("recheck", "recheck"), ("actions", "collect"), ("reconcile", "recheck")])
def test_runs_that_die_on_the_split_night_leave_a_night_that_can_be_finished(nightly, deaths):
    """A pending order of 50 old shares is 5 new ones, however often the night is restarted."""
    con = nightly.connect()
    con.execute("INSERT INTO sim_orders VALUES (2,'b','AA','buy',50,?,'pending',NULL)", [PREV])
    con.close()
    source = Source(0.1, 0.9, late=0)
    order = ("collect", "actions", "recheck", "reconcile")
    for last in deaths:
        nightly(source, EX, only=order[:order.index(last) + 1])
    nightly(source, EX)
    con = nightly.connect()
    assert con.execute("SELECT qty FROM sim_orders WHERE id=2").fetchall() == [(pytest.approx(5.0),)]
    assert equity(con, EX) == pytest.approx(99_000)
    con.close()


def test_a_split_that_cannot_be_settled_keeps_the_bar_out_and_the_next_night_heals(nightly, monkeypatch):
    source = Source(0.1, 0.9, late=0)
    monkeypatch.setattr(repair_integrity, "source_closes", lambda *_a: {})
    nightly(source, EX)
    con = nightly.connect()
    assert equity(con, EX) == pytest.approx(100_000)
    assert con.execute("SELECT MAX(date) FROM prices").fetchone()[0] == PREV
    con.close()
    monkeypatch.undo()


# ---- single defects found by the 2026-12-23 review --------------------------------------------
@pytest.fixture
def book(con):
    db.init_actions_schema(con)
    con.execute("CREATE TABLE IF NOT EXISTS prices (ticker VARCHAR, date DATE, open DOUBLE, high DOUBLE, "
                "low DOUBLE, close DOUBLE, volume BIGINT, source VARCHAR, fetched_at TIMESTAMP, "
                "first_fetched_at TIMESTAMP, PRIMARY KEY (ticker,date))")
    con.execute("INSERT INTO portfolios (id,name,strategy,config,created,active,cash,initial_cash) "
                "VALUES ('b','b','x','{}',?,TRUE,100000,100000)", [HISTORY[0]])
    return con


def restated(con, ratio: float, *, opens: dict[date, float] | None = None):
    """The source's restated bars were stored before the split was adjudicated."""
    for day in [*HISTORY, EX]:
        px = (opens or {}).get(day, 100.0) / ratio
        insert_bars(con, "AA", [day], open_=px, close=100.0 / ratio, volume=2_000_000)


@pytest.mark.parametrize("next_open", [100.0, 104.0])
def test_a_deferred_fill_still_proves_its_lot_is_on_the_old_scale(book, next_open):
    """Filled at session one's open and booked on session two, whose own open differs by 4%."""
    first, booked = HISTORY[-3:-1]
    fill(book, 1, "buy", 10, booked, 100.0, signal=HISTORY[-4])
    restated(book, 2.0, opens={first: 100.0, booked: next_open})
    assert actions.decide_split(book, "AA", EX, 2.0)[0] == "noop_restated"
    assert portfolio.get_positions(book, "b")["AA"]["qty"] == pytest.approx(20)


def test_entitlement_projections_scale_the_same_lots_as_the_book(book):
    fill(book, 1, "buy", 10, HISTORY[-3], 100.0)
    restated(book, 2.0)
    actions.decide_split(book, "AA", EX, 2.0)
    shown = ledger.projected_states_at_closes(book, "b", {NEXT})[NEXT]["positions"]["AA"]["qty"]
    assert shown == pytest.approx(portfolio.get_positions(book, "b")["AA"]["qty"]) == pytest.approx(20)


def test_a_rebuild_cut_short_leaves_the_split_unrecorded_so_the_rerun_finishes_it(book, monkeypatch):
    fill(book, 1, "buy", 10, HISTORY[-3], 100.0)
    restated(book, 2.0)
    before = portfolio.get_cash(book, "b")
    with monkeypatch.context() as m:
        m.setattr(ledger, "apply_event", lambda *_a, **_k: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            actions.decide_split(book, "AA", EX, 2.0)
    assert book.execute("SELECT COUNT(*) FROM split_adjustments").fetchone()[0] == 0
    assert portfolio.get_cash(book, "b") == before
    actions.decide_split(book, "AA", EX, 2.0)
    assert portfolio.get_positions(book, "b")["AA"]["qty"] == pytest.approx(20)


def test_a_retry_that_no_longer_replays_is_reported_and_does_not_stop_the_night(book, monkeypatch):
    """Ten old shares were sold as if they were new ones before the split was settled."""
    monkeypatch.setattr(repair_integrity, "datetime", Clock)
    monkeypatch.setattr(actions, "datetime", Clock)
    Clock.today = date(2026, 12, 18)
    after = [EX, NEXT, date(2026, 12, 17)]
    insert_bars(book, "AA", HISTORY, open_=100.0, close=100.0, volume=2_000_000)
    insert_bars(book, "AA", after, open_=900.0, close=900.0, volume=200_000)
    fill(book, 1, "buy", 10, HISTORY[-3], 100.0)
    fill(book, 2, "sell", 10, NEXT, 900.0)
    book.execute("CREATE TABLE IF NOT EXISTS universe (ticker VARCHAR, yf_ticker VARCHAR)")
    book.execute("INSERT INTO split_adjustments VALUES ('AA',?,0.1,'skipped_sanity',NULL,NULL,0,now())", [EX])
    monkeypatch.setattr(repair_integrity, "source_closes",
                        lambda *_a: {**{d: 1000.0 for d in HISTORY}, **{d: 900.0 for d in after}})
    cash = portfolio.get_cash(book, "b")
    assert actions._retry_no_bars_splits(book)["applied"] == 0
    assert portfolio.get_cash(book, "b") == cash
    assert book.execute("SELECT outcome FROM split_adjustments").fetchone()[0] == "skipped_sanity"
    assert book.execute("SELECT COUNT(*) FROM audit_log WHERE action='split_retry_refused'").fetchone()[0] == 1


@pytest.mark.parametrize("ratio", [2.0, 0.1])
def test_a_dividend_that_lands_after_a_later_split_pays_what_the_old_shares_earned(book, ratio):
    """100 shares earned 2.00 each; the source now quotes it per new share."""
    insert_bars(book, "AA", [*HISTORY, EX, NEXT], open_=100.0, close=100.0, volume=2_000_000)
    fill(book, 1, "buy", 100, HISTORY[-5], 100.0)
    paid = HISTORY[-2]
    book.execute("INSERT INTO split_adjustments VALUES ('AA',?,?,'applied',NULL,NULL,0,now())", [EX, ratio])
    seen = datetime(2026, 12, 16, 22, 30)
    book.execute("INSERT INTO corporate_actions VALUES ('AA',?,'split',?,'yfinance',?), "
                 "('AA',?,'dividend',?,'yfinance',?)", [EX, ratio, seen, paid, 2.0 / ratio, seen])
    assert portfolio.credit_dividends(book, NEXT)["amount"] == pytest.approx(200.0)


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("paid", [EX, HISTORY[-2]])
@pytest.mark.parametrize("outcome", ["applied", "noop_restated"])
def test_postsplit_dividend_quote_uses_one_share_basis(book, cached, paid, outcome):
    from contextlib import nullcontext

    from sim import calendar

    price = 400 if outcome == "noop_restated" else 100
    insert_bars(book, "AA", HISTORY, open_=price, close=price)
    fill(book, 1, "buy", 10.5, HISTORY[-3], 100)
    seen = datetime(2026, 12, 16, 22)
    book.execute("INSERT INTO split_adjustments VALUES ('AA',?,0.25,?,NULL,NULL,0,?)",
                 [EX, outcome, seen])
    book.execute("INSERT INTO corporate_actions VALUES ('AA',?,'split',0.25,'yfinance',?),"
                 "('AA',?,'dividend',6,'yfinance',?)", [EX, seen, paid, seen])
    with calendar.replay_price_cache(book) if cached else nullcontext():
        if paid == EX:
            cash = portfolio.get_cash(book, "b")
            with pytest.raises(ValueError, match="ambiguous same-day dividend units"):
                portfolio.credit_dividends(book, NEXT)
            assert portfolio.get_cash(book, "b") == cash
            assert not book.execute("SELECT * FROM sim_dividends").fetchall()
        else:
            assert portfolio.credit_dividends(book, NEXT)["amount"] == 10.5 * 0.25 * 6
            assert portfolio.credit_dividends(book, NEXT)["credited"] == 0


@pytest.mark.parametrize("cached", [False, True])
def test_restated_split_evidence_belongs_to_the_book_that_traded(book, cached):
    from contextlib import nullcontext

    from sim import calendar

    restated(book, 2)
    old_day, new_day, paid = HISTORY[-5], HISTORY[-4], HISTORY[-2]
    fill(book, 1, "buy", 12.5, old_day, 100)
    book.execute("INSERT INTO portfolios SELECT * REPLACE ('new' AS id) FROM portfolios WHERE id='b'")
    book.execute("INSERT INTO sim_fills VALUES (2,'new','AA','buy',25,?,50,50,0,0)", [new_day])
    # Later fills in b already face the new scale; only the preceding lot changes units.
    fill(book, 3, "buy", 1, new_day, 50)
    seen = datetime(2026, 12, 16, 22)
    book.execute("INSERT INTO split_adjustments VALUES ('AA',?,2,'noop_restated',NULL,?,0,?)",
                 [EX, EX, seen])
    book.execute("INSERT INTO corporate_actions VALUES ('AA',?,'split',2,'yfinance',?),"
                 "('AA',?,'dividend',1.5,'yfinance',?)", [EX, seen, paid, seen])
    with calendar.replay_price_cache(book) if cached else nullcontext():
        portfolio.rebuild_state(book)
        assert book.execute("SELECT portfolio_id,qty FROM sim_positions ORDER BY 1").fetchall() == [
            ("b", 26), ("new", 25)]
        portfolio.credit_dividends(book, NEXT)
        assert book.execute("SELECT portfolio_id,amount FROM sim_dividends ORDER BY 1").fetchall() == [
            ("b", 39), ("new", 37.5)]


@pytest.mark.parametrize("later", ["applied", "noop_restated"])
def test_later_split_does_not_erase_an_older_lots_basis_evidence(book, later):
    day = HISTORY[-4]
    restated(book, 2)
    fill(book, 1, "buy", 10, day, 100)
    book.execute("INSERT INTO portfolios SELECT * REPLACE ('new' AS id) FROM portfolios WHERE id='b'")
    book.execute("INSERT INTO sim_fills VALUES (2,'new','AA','buy',10,?,50,50,0,0)", [day])
    book.execute("INSERT INTO split_adjustments VALUES ('AA',?,2,'noop_restated',NULL,?,0,now())",
                 [EX, EX])
    portfolio.rebuild_state(book)
    assert portfolio.get_positions(book, "b")["AA"]["qty"] == 20
    assert portfolio.get_positions(book, "new")["AA"]["qty"] == 10

    book.execute("INSERT INTO split_adjustments VALUES ('AA',?,4,?,NULL,?,?,now())",
                 [NEXT, later, NEXT, 30 if later == "applied" else 0])
    book.execute("UPDATE prices SET open=open/4, high=high/4, low=low/4, close=close/4")
    portfolio.rebuild_state(book)
    for portfolio_id, qty in (("b", 80), ("new", 40)):
        assert portfolio.get_positions(book, portfolio_id)["AA"]["qty"] == qty
        assert ledger.projected_state(book, portfolio_id)["positions"]["AA"]["qty"] == qty
    seen = datetime(2026, 12, 16, 22)
    book.execute("INSERT INTO corporate_actions VALUES ('AA',?,'split',2,'yfinance',?),"
                 "('AA',?,'split',4,'yfinance',?),('AA',?,'dividend',1,'yfinance',?)",
                 [EX, seen, NEXT, seen, HISTORY[-2], seen])
    assert portfolio.credit_dividends(book, NEXT)["amount"] == 120
    assert book.execute("SELECT portfolio_id,amount FROM sim_dividends ORDER BY 1").fetchall() == [
        ("b", 80), ("new", 40)]


def test_only_the_first_trusted_open_can_prove_a_deferred_fills_split_units(book):
    booked = HISTORY[-2]
    restated(book, 2, opens={booked: 50})
    book.execute("UPDATE prices SET low=least(open,close), high=greatest(open,close)")
    fill(book, 1, "buy", 10, booked, 50, signal=HISTORY[-4])
    # This book already traded on the first split's basis. A later open in the
    # booking interval looks like an extra split, but the fill never faced it.
    book.execute("INSERT INTO split_adjustments VALUES ('AA',?,2,'noop_restated',NULL,?,0,now())",
                 [EX, EX])
    book.execute("INSERT INTO split_adjustments VALUES ('AA',?,4,'applied',NULL,?,30,now())", [NEXT, NEXT])
    book.execute("UPDATE prices SET open=open/4, high=high/4, low=low/4, close=close/4")
    assert ledger.projected_state(book, "b")["positions"]["AA"]["qty"] == 40


def test_offsetting_splits_cannot_identify_a_legacy_fills_share_basis(book):
    restated(book, 2)
    fill(book, 1, "buy", 10, HISTORY[-3], 100)
    actions.decide_split(book, "AA", EX, 2)
    fill(book, 2, "buy", 3, EX, 50)
    before = ledger.state(book, "b")
    with pytest.raises(ValueError, match="ambiguous split basis"):
        actions._restate(book, "AA", NEXT, 0.5, NEXT)
    assert ledger.state(book, "b") == before
    assert book.execute("SELECT ex_date FROM split_adjustments").fetchall() == [(EX,)]


@pytest.mark.parametrize("old_day", [HISTORY[-4], HISTORY[-3]])
def test_conflicting_recorded_units_cannot_become_one_dated_book_conversion(book, old_day):
    restated(book, 2)
    fill(book, 1, "buy", 10, HISTORY[-4], 50)
    fill(book, 2, "buy", 3, old_day, 100)
    before = ledger.state(book, "b")
    with pytest.raises(ValueError, match="conflicting split units"):
        actions.decide_split(book, "AA", EX, 2)
    assert ledger.state(book, "b") == before
    assert not book.execute("SELECT * FROM split_adjustments").fetchall()


def test_close_only_copy_does_not_need_open_evidence_without_an_exposed_fill(book):
    book.execute("CREATE TEMP TABLE prices AS SELECT ticker,date,close FROM main.prices")
    book.execute("INSERT INTO split_adjustments VALUES ('AA',?,2,'noop_restated',NULL,?,0,now())",
                 [EX, EX])
    assert ledger.projected_state(book, "b")["positions"] == {}
    fill(book, 1, "buy", 10, HISTORY[-3], 100)
    with pytest.raises(ValueError, match="cannot verify split basis without complete bars"):
        ledger.projected_state(book, "b")


def test_checkpoint_notices_a_second_split_in_an_already_known_ticker(book):
    restated(book, 2)
    fill(book, 1, "buy", 10, HISTORY[-3], 100)
    actions.decide_split(book, "AA", EX, 2)

    def projected_qty():
        return ledger.projected_states_at_closes(book, "b", {NEXT})[NEXT]["positions"]["AA"]["qty"]

    with ledger.projection_checkpoints():
        assert projected_qty() == 20
        actions._restate(book, "AA", NEXT, 4, NEXT)
        assert projected_qty() == 80


def test_null_restatement_count_does_not_move_an_applied_split_to_the_fill_day(book):
    restated(book, 2)
    fill(book, 1, "buy", 10, HISTORY[-3], 50)
    book.execute("INSERT INTO split_adjustments(ticker,ex_date,ratio,outcome) "
                 "VALUES ('AA',?,2,'applied')", [EX])
    assert ledger.projected_state(book, "b", through=HISTORY[-1])["positions"]["AA"]["qty"] == 10
    assert ledger.projected_state(book, "b", through=EX)["positions"]["AA"]["qty"] == 20


def test_untrusted_open_does_not_silently_drop_a_legacy_fills_unit_evidence(book):
    restated(book, 2)
    fill(book, 1, "buy", 10, HISTORY[-4], 100)
    book.execute("UPDATE prices SET volume=0 WHERE date=?", [HISTORY[-4]])
    before = ledger.state(book, "b")
    with pytest.raises(ValueError, match="split basis has no trusted open"):
        actions.decide_split(book, "AA", EX, 2)
    assert ledger.state(book, "b") == before
    assert not book.execute("SELECT * FROM split_adjustments").fetchall()


def test_a_ticket_sent_before_the_open_after_a_missed_night_cannot_fill_in_the_past():
    from server import tickets

    before_the_open = datetime.fromisoformat("2026-12-16T08:00:00-05:00")
    assert tickets.signal_date(PREV, before_the_open) == EX
    assert tickets.signal_date(EX, before_the_open) == EX


@pytest.mark.parametrize("ratio", [2.0, 0.1])
def test_a_session_replayed_after_a_later_split_keeps_its_new_shares(book, ratio):
    """Sessions missed in a host move are replayed once a January split is on record: the bars
    are already restated, so what the replay buys and sells are new shares. A rebuild (the next
    split in any name, a --rerun, a dividend) scaled them a second time."""
    old, sold, bought = HISTORY[-8], HISTORY[-4], HISTORY[-2]
    restated(book, ratio)
    insert_bars(book, "AA", [NEXT], open_=100.0 / ratio, close=100.0 / ratio, volume=2_000_000)
    fill(book, 1, "buy", 100, old, 100.0)
    book.execute("INSERT INTO split_adjustments VALUES ('AA',?,?,'applied',NULL,?,30,now())", [EX, ratio, EX])
    portfolio.rebuild_state(book, ["b"])
    fill(book, 2, "sell", 40 * ratio, sold, 100.0 / ratio)
    fill(book, 3, "buy", 10 * ratio, bought, 100.0 / ratio)
    assert portfolio.get_positions(book, "b")["AA"]["qty"] == pytest.approx(70 * ratio)
    cash = portfolio.get_cash(book, "b")
    portfolio.rebuild_state(book, ["b"])
    assert portfolio.get_positions(book, "b")["AA"]["qty"] == pytest.approx(70 * ratio)
    assert portfolio.get_cash(book, "b") == pytest.approx(cash) == pytest.approx(93_000)
    assert ledger.projected_state(book, "b")["positions"]["AA"]["qty"] == pytest.approx(70 * ratio)
    # A second split after the replay, in the same name, does not hide the first one's proof.
    book.execute("INSERT INTO split_adjustments VALUES ('AA',?,4,'applied',NULL,?,31,now())", [NEXT, NEXT])
    book.execute("UPDATE prices SET open=open/4, high=high/4, low=low/4, close=close/4")
    assert ledger.projected_state(book, "b")["positions"]["AA"]["qty"] == pytest.approx(280 * ratio)
    book.execute("DELETE FROM split_adjustments WHERE ex_date=?", [NEXT])
    book.execute("UPDATE prices SET open=open*4, high=high*4, low=low*4, close=close*4")
    # Quoted per new share by an answer that knew the split: 60 old shares are worth 60 x ratio.
    seen = datetime(2026, 12, 16, 22, 30)
    book.execute("INSERT INTO corporate_actions VALUES ('AA',?,'split',?,'yfinance',?), "
                 "('AA',?,'dividend',?,'yfinance',?)", [EX, ratio, seen, HISTORY[-3], 2.0 / ratio, seen])
    assert portfolio.credit_dividends(book, NEXT)["amount"] == pytest.approx(120.0)


@pytest.mark.parametrize("ratio", [2.0, 0.1])
def test_an_order_signalled_on_the_ex_date_is_restated_with_the_shares_it_was_sized_on(nightly, ratio):
    """The ex-date bar was refused that night, so the exit was sized on the old close and the old
    shares. Only orders signalled earlier were rescaled: a 2:1 split then sold half the holding,
    and a buy after a 1:10 one asked for ten times too much."""
    source = Source(ratio, 0.9, late=1)
    nightly(source, EX)
    con = nightly.connect()
    con.execute("INSERT INTO sim_orders VALUES (2,'b','AA','sell',100,?,'pending',NULL)", [EX])
    con.close()
    nightly(source, NEXT)
    con = nightly.connect()
    assert con.execute("SELECT qty FROM sim_orders WHERE id=2").fetchone()[0] == pytest.approx(100 * ratio)
    assert con.execute("SELECT qty FROM sim_positions").fetchone()[0] == pytest.approx(100 * ratio)


@pytest.mark.parametrize("answered, admitted", [(date(2026, 12, 25), 0), (date(2026, 12, 28), 1)])
def test_a_holiday_answer_does_not_rule_out_a_split_on_the_day_before(book, answered, admitted):
    """Held shares halve on 24 December. The source records a split on the next session, so the
    25 December run's "no split" let the new price in beside the old shares."""
    days = sessions(date(2026, 12, 24), 22)
    insert_bars(book, "AA", days[:-1], open_=100.0, close=100.0, volume=2_000_000)
    fill(book, 1, "buy", 10, days[-5], 100.0)
    db.insert_actions_fetch_log(book, [{"ticker": "AA", "n_splits": 0, "n_dividends": 0,
                                        "status": "empty"}], fetched_on=answered)
    closes = [*[100.0] * 21, 50.0]
    db.upsert_prices(book, pd.DataFrame({"ticker": "AA", "date": days, "open": closes, "high": closes,
                                         "low": closes, "close": closes, "volume": 2_000_000}))
    assert book.execute("SELECT COUNT(*) FROM prices WHERE date=?", [days[-1]]).fetchone()[0] == admitted
