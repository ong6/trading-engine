"""A later directory must not change the screen or the month-end order book."""
from datetime import date, timedelta

import pytest

from engine import screen
from engine.lib import db
from sim import league, nyse
from sim.schema import init_sim_schema
from tests.conftest import insert_bars

DAY = date(2026, 12, 31)
LATER = date(2027, 1, 25)


def plant(path, later):
    days = [DAY - timedelta(days=i) for i in reversed(range(390))
            if nyse.is_session(DAY - timedelta(days=i))]
    with db.connect(path) as con:
        db.init_schema(con)
        db.init_actions_schema(con)
        init_sim_schema(con)
        for index, name in enumerate(("GONE", "OLD", "THIN", "STAY", "FUND")):
            con.execute("INSERT INTO universe (ticker,name,active,liquid,etf) "
                        "VALUES (?,?,true,true,?)", [name, name, name == "FUND"])
            closes = [10 + i * (index + 1) / 200 for i in range(len(days))]
            insert_bars(con, name, days, open_=closes, close=closes,
                        high=[x + 0.5 for x in closes], low=[x - 0.5 for x in closes])
        con.execute("INSERT INTO universe_snapshot SELECT ?,ticker,name,exchange,etf,"
                    "member,active,liquid FROM universe", [DAY])
        con.execute("INSERT INTO portfolios (id,name,strategy,config,created,active,cash,"
                    "initial_cash) VALUES ('book','book','xs_momentum_12_1',"
                    """'{"cadence":"monthly"}',?,true,10000,10000)""",
                    [days[0]])
        con.execute("INSERT INTO sim_equity VALUES ('book',?,10000,10000,0)", [days[-2]])
        if later:
            con.execute("UPDATE universe SET active=false WHERE ticker IN ('GONE','OLD')")
            con.execute("UPDATE universe SET liquid=false WHERE ticker='THIN'")
            con.execute("UPDATE universe SET name='Daily Inverse Fund' WHERE ticker='FUND'")
            for ticker in ("RENAMED", "IPO"):
                con.execute("INSERT INTO universe (ticker,active,liquid,etf) "
                            "VALUES (?,true,true,false)", [ticker])
                # A later backfill may include pre-listing/pre-rename price history.
                con.execute("INSERT INTO prices SELECT * REPLACE (? AS ticker) "
                            "FROM prices WHERE ticker='OLD'", [ticker])
            con.execute("INSERT INTO universe_snapshot SELECT ?,ticker,name,exchange,etf,"
                        "member,active,liquid FROM universe", [LATER])


@pytest.mark.parametrize("stage", ["screen", "league"])
def test_december_decisions_ignore_the_january_directory(tmp_path, stage):
    def decisions(later):
        root = tmp_path / str(later)
        path = root / "store.db"
        plant(path, later)
        if stage == "screen":
            assert screen.run(str(path), root, DAY.isoformat(), False,
                              universe_policy="ex-leveraged") == 0
            query = "SELECT * FROM screen_results ORDER BY ticker"
        else:
            assert league.run(str(path), root, DAY.isoformat(), False, False) == 0
            query = "SELECT ticker,side,qty,signal_date FROM sim_orders ORDER BY ticker"
        with db.connect(path, read_only=True) as con:
            return con.execute(query).fetchall()

    nightly = decisions(False)
    assert len(nightly) == (5 if stage == "screen" else 4)
    assert decisions(True) == nightly


def full_market(con):
    from sim import settle

    db.init_mining_schema(con)
    db.init_signals_schema(con)
    con.execute(settle.SETTLEMENTS_DDL)


def output(con):
    return [con.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall() for table in
            ("screen_results", "sim_orders", "sim_fills", "sim_dividends", "sim_positions",
             "sim_equity", "sim_execution_attempts")]


def night(con, root, day):
    assert screen._run(con, root, day.isoformat(), rerun=False, skip_if_done=True) == 0
    assert league.step(con, day, root, rerun=False, skip_if_done=True) == 0


def seed_entitlement(con, ticker="GONE"):
    from sim import ledger
    from sim.schema import next_order_id

    oid = next_order_id(con)
    bought = DAY - timedelta(days=15)
    px = con.execute("SELECT open FROM prices WHERE ticker=? AND date=?", [ticker, bought]).fetchone()[0]
    con.execute("INSERT INTO sim_orders VALUES (?,'book',?,'buy',10,?,'filled',NULL)",
                [oid, ticker, bought - timedelta(days=1)])
    con.execute("INSERT INTO sim_fills VALUES (?,'book',?,'buy',10,?,?,?,0,0)", [oid, ticker, bought, px, px])
    ledger.apply_fill(con, dict(order_id=oid, portfolio_id="book", ticker=ticker, side="buy",
                                qty=10, fill_px=px, fill_date=bought))


def later_observation(con, case):
    if case == "split":
        con.execute("UPDATE prices SET close=close/4,open=open/4,high=high/4,low=low/4,"
                    "volume=volume*4 WHERE ticker='STAY'")
    elif case == "dividend":
        con.execute("INSERT INTO corporate_actions VALUES "
                    "('GONE',?,'dividend',1,'fixture',?)", [DAY - timedelta(days=3), LATER])
    else:
        con.execute("INSERT INTO price_quarantine (ticker,status,reason,confirmed_at) "
                    "VALUES ('THIN','active','later hold',?)", [LATER])


@pytest.mark.parametrize("case", ["split", "dividend", "quarantine"])
def test_replay_uses_the_original_market_observation(tmp_path, case):
    import shutil

    from sim import session_replay

    inputs, late = (tmp_path / name for name in ("inputs.db", "late.db"))
    plant(inputs, False)
    with db.connect(inputs) as con:
        full_market(con)
        seed_entitlement(con)
    shutil.copyfile(inputs, late)
    with db.connect(late) as con:
        later_observation(con, case)
        session_replay.bind_market(con, inputs, DAY)
        night(con, tmp_path / "replay", DAY)
        actual = output(con)
    with db.connect(inputs) as con:
        night(con, tmp_path / "truth", DAY)
        assert actual == output(con)


@pytest.mark.parametrize("refetched", [False, True])
def test_next_open_after_split_uses_the_pending_orders_new_units(tmp_path, refetched):
    import shutil

    from engine import actions
    from sim import session_replay

    capture, state = (tmp_path / name for name in ("market.db", "state.db"))
    plant(capture, False)
    next_day = nyse.next_session(DAY)
    with db.connect(capture) as con:
        seed_entitlement(con, "OLD")
        full_market(con)
        night(con, tmp_path / "truth", DAY)
        pending = "SELECT qty FROM sim_orders WHERE ticker='OLD' AND status='pending'"
        old_qty = con.execute(pending).fetchone()[0]
    shutil.copyfile(capture, state)
    with db.connect(capture) as con:
        for ticker, close in con.execute("SELECT ticker,close FROM prices WHERE date=?",
                                         [DAY]).fetchall():
            px = close / 2 if ticker == "OLD" else close
            insert_bars(con, ticker, [next_day], open_=px, close=px, high=px+0.5, low=px-0.5)
        con.execute("INSERT INTO universe_snapshot SELECT * REPLACE (? AS snapshot_date) "
                    "FROM universe_snapshot WHERE snapshot_date=?", [next_day, DAY])
        if refetched:
            incoming = con.execute("SELECT ticker,date,close/2 AS close FROM prices "
                                   "WHERE ticker='OLD' AND date<?", [next_day]).fetch_df()
            incoming["date"] = incoming.date.dt.date
            actions.record_split_like_rewrites(con, incoming)
            con.execute("UPDATE prices SET open=open/2,high=high/2,low=low/2,close=close/2,"
                        "volume=volume*2 WHERE ticker='OLD' AND date<?", [next_day])
        assert actions.decide_split(con, "OLD", next_day, 2)[0] == (
            "noop_restated" if refetched else "applied")
        # The fixture models the producer having actually observed the split that night.
        con.execute("UPDATE split_adjustments SET applied_at=?", [next_day])
        con.execute("UPDATE audit_log SET ts=?", [next_day])
    with db.connect(state) as con:
        assert session_replay.checkpoint(con, next_day) == DAY
        session_replay.bind_market(con, capture, next_day)
        session_replay.advance_share_basis(con, next_day)
        session_replay.advance_share_basis(con, next_day)  # interrupted before screen
        assert con.execute(pending).fetchone() == (2*old_qty,)
        assert con.execute("SELECT qty FROM sim_positions WHERE ticker='OLD'").fetchone() == (20,)
        night(con, tmp_path / "replay", next_day)
        actual = output(con)
        assert con.execute("SELECT max(fill_date) FROM sim_fills WHERE ticker='OLD'").fetchone() == (next_day,)
    with db.connect(capture) as con:
        night(con, tmp_path / "truth", next_day)
        assert actual == output(con)


@pytest.mark.parametrize("bad", [date(2026, 12, 29), date(2027, 1, 1), date(2027, 1, 4)])
def test_no_backwards_holiday_or_skipped_replay(tmp_path, bad):
    from sim import session_replay

    path = tmp_path / "state.db"
    plant(path, False)
    with db.connect(path) as con:
        with pytest.raises(ValueError, match="newer than|not an exchange session|session gap"):
            session_replay.checkpoint(con, bad)


def test_later_observation_with_an_old_market_date_is_not_a_capture(tmp_path):
    from sim import session_replay

    path = tmp_path / "not-a-capture.db"
    plant(path, False)
    with db.connect(path) as con:
        full_market(con)
        con.execute("UPDATE prices SET fetched_at=? WHERE date=?", [LATER, DAY])
    with db.connect(tmp_path / "state.db") as con:
        with pytest.raises(ValueError, match="prices contains observations after"):
            session_replay.bind_market(con, path, DAY)


def test_cannot_attach_a_protected_source_through_a_symlink(tmp_path, monkeypatch):
    from engine.lib import store_limits
    from sim import session_replay

    root = tmp_path / "protected"
    capture = root / "capture.db"
    plant(capture, False)
    with db.connect(capture) as con:
        full_market(con)
    alias = tmp_path / "day.duckdb"
    alias.symlink_to(capture)
    monkeypatch.setattr(store_limits, "STORE_ROOT", root)
    with db.connect(tmp_path / "work.db") as con:
        with pytest.raises(ValueError, match="outside the operational store"):
            session_replay.bind_market(con, alias, DAY)
        assert con.execute("SELECT 1 FROM duckdb_databases() WHERE database_name='captured'").fetchone() is None


@pytest.mark.slow
def test_sixteen_sessions_resume_between_screen_and_league(tmp_path):
    import shutil

    from sim import session_replay

    truth, capture, work = (tmp_path / f"{n}.db" for n in ("truth", "capture", "work"))
    plant(truth, False)
    with db.connect(truth) as con:
        full_market(con)
        con.execute("INSERT INTO screen_results (run_date,ticker,passes_template) "
                    "VALUES (?,'OLD',false)", [DAY - timedelta(days=1)])
    shutil.copyfile(truth, work)
    day = DAY
    for index in range(16):
        if index:
            prev, day = day, nyse.next_session(day)
            with db.connect(truth) as con:
                con.execute("INSERT INTO prices SELECT * REPLACE (? AS date) FROM prices "
                            "WHERE date=?", [day, prev])
                con.execute("INSERT INTO universe_snapshot SELECT * REPLACE (? AS snapshot_date) "
                            "FROM universe_snapshot WHERE snapshot_date=?", [day, prev])
        shutil.copyfile(truth, capture)
        with db.connect(truth) as con:
            night(con, tmp_path / "truth", day)
            expected = output(con)
        if index == 7:
            with db.connect(work) as con:
                session_replay.checkpoint(con, day)
                session_replay.bind_market(con, capture, day)
                assert screen._run(con, tmp_path / "work", day.isoformat(), False) == 0
        for _ in range(2 if index == 7 else 1):
            with db.connect(work) as con:
                session_replay.checkpoint(con, day)
                session_replay.bind_market(con, capture, day)
                session_replay.advance_share_basis(con, day)
                night(con, tmp_path / "work", day)
                assert output(con) == expected
