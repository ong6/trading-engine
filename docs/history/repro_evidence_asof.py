"""Outstanding as-of counterexamples; run explicitly with pytest on synthetic inputs."""
from datetime import timedelta

import duckdb
import pytest

from engine.lib import db
from farm.backtest import hist_screen
from farm.backtest.replay import _populate_scratch
from sim.strategies.configs import config_by_id
from tests.test_screen import LAST, _decision_inputs
from tests.test_strategy_future_invariance import DAY, DAYS, NEXT, _bytes, _orders, _plant


def _decide(con, book):
    config = config_by_id(book)
    return _bytes(_orders(con, book, config["strategy"], config["params"]))


@pytest.mark.parametrize("book", ["mr_overlay", "turtle_breakout"])
def test_raw_callback_with_future_fills(book):
    with duckdb.connect(":memory:") as con:
        _plant(con)
        before = _decide(con, book)
        con.execute("INSERT INTO sim_fills (portfolio_id,ticker,side,fill_date,qty) "
                    "VALUES (?,'HELD','sell',?,1)", [book, NEXT])
        assert _decide(con, book) == before


def test_raw_callback_with_backdated_late_dividend():
    with duckdb.connect(":memory:") as con:
        _plant(con)
        before = _decide(con, "dual_momentum")
        con.execute("INSERT INTO corporate_actions (ticker,ex_date,kind,value,fetched_at) "
                    "VALUES ('BIL',?,'dividend',1000,?)", [DAYS[-2], NEXT])
        assert _decide(con, "dual_momentum") == before


def test_disclosed_legacy_scratch_uses_latest_fundamentals(tmp_path):
    with duckdb.connect(":memory:") as source:
        _plant(source)
        out = []
        for late in (False, True):
            if late:
                source.execute("INSERT INTO fundamentals SELECT * REPLACE (? AS as_of, "
                               "0 AS market_cap) FROM fundamentals", [NEXT])
            with duckdb.connect(":memory:") as scratch:
                _populate_scratch(source, scratch, tmp_path, DAYS[-2], DAY)
                out.append(_decide(scratch, "low_vol"))
        assert out[0] == out[1]


def test_missing_future_session_cannot_promote_thursday_to_a_weekly_signal():
    with duckdb.connect(":memory:") as con:
        _plant(con)
        thursday = DAYS[-2]
        con.execute("UPDATE screen_results SET run_date=?", [thursday])
        con.execute("INSERT INTO prices SELECT * REPLACE (? AS date) FROM prices WHERE date=?",
                    [NEXT, DAY])
        before = _bytes(_orders(con, "momo_stopped", "momo_stopped", {}, day=thursday))
        con.execute("DELETE FROM prices WHERE date=?", [DAY])
        assert _bytes(_orders(con, "momo_stopped", "momo_stopped", {}, day=thursday)) == before


def test_historical_name_filter_does_not_use_a_later_name(tmp_path):
    path = tmp_path / "screen.db"
    _decision_inputs(path)
    with db.connect(path) as con:
        def passing():
            con.execute("CREATE TEMP TABLE result AS SELECT * FROM screen_results LIMIT 0")
            try:
                hist_screen.screen_sessions(con, [LAST], membership="prices", table="result",
                                            universe_policy="ex-leveraged")
                return con.execute("SELECT ticker FROM result WHERE passes_template ORDER BY ticker").fetchall()
            finally:
                con.execute("DROP TABLE result")
        before = passing()
        assert before == [("LEAD",)]
        con.execute("UPDATE universe SET name='Ordinary',etf=false WHERE ticker='GEAR'")
        con.execute("INSERT INTO universe_snapshot SELECT ?,ticker,name,exchange,etf,"
                    "member,active,liquid FROM universe", [LAST + timedelta(days=1)])
        assert passing() == before
