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
                    """'{"cadence":"monthly","params":{"n":4}}',?,true,10000,10000)""",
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
