"""Same as-of book, different subsequent markets: compare full public strategy intents."""
import json
from contextlib import ExitStack
from dataclasses import asdict
from datetime import date, timedelta

import duckdb
import pytest

from engine.lib import db
from sim import calendar, nyse, session_replay, settle
from sim.schema import init_sim_schema
from sim.strategies import REGISTRY, base, get_strategy
from sim.strategies.base import PortfolioView
from sim.strategies.configs import CONFIGS
from sim.strategies.sector_momentum import SECTORS
from tests.conftest import insert_bars

DAY = date(2024, 5, 31)  # Friday and month end.
NEXT = nyse.next_session(DAY)
DAYS = [d for i in reversed(range(440)) if nyse.is_session(d := DAY - timedelta(days=i))]
BOOKS = [(c["id"], c["strategy"], c["params"]) for c in CONFIGS]
BOOKS += [(s, s, {}) for s in sorted(REGISTRY.keys() - {s for _, s, _ in BOOKS})]
STOCKS = ("DIP", "EVENT", "HELD", "RISE")
ETFS = sorted({*SECTORS, "SPY", "BIL", "EFA", "TLT", "EEM", "IEF", "GLD", "DBC",
               "VNQ", "HYG", "LQD"})


def _plant(con):
    db.init_schema(con)
    db.init_actions_schema(con)
    db.init_mining_schema(con)
    db.init_signals_schema(con)
    init_sim_schema(con)
    for i, name in enumerate((*STOCKS, *ETFS), start=1):
        closes = [100 + j * (0.05 + i / 200) + 0.2 * (j % 3) for j in range(len(DAYS))]
        if name == "BIL":
            closes = [100] * len(DAYS)
        if name == "DIP":
            closes[-6:] = [closes[-7] - j for j in range(1, 7)]
        if name == "EVENT":
            closes[-1] *= 1.20
        if name == "HELD":
            closes[-2:] = [closes[-3] / 2] * 2
        insert_bars(con, name, DAYS, open_=closes, close=closes,
                    high=[p + 1 for p in closes], low=[p - 1 for p in closes],
                    volume=[1_000_000] * (len(DAYS) - 1) + [5_000_000])
        con.execute("INSERT INTO universe (ticker,etf,active,liquid) VALUES (?,?,true,true)",
                    [name, name in ETFS])
    con.execute("INSERT INTO screen_results (run_date,ticker,rs_rank,passes_template) "
                "SELECT ?,ticker,90-row_number() OVER (ORDER BY ticker),true "
                "FROM universe WHERE NOT etf", [DAY])
    con.execute("INSERT INTO fundamentals (ticker,as_of,market_cap,sector,quote_type) "
                "SELECT ticker,?,1e10,ticker,'EQUITY' FROM universe WHERE NOT etf", [DAY])
    con.execute("INSERT INTO earnings_calendar (ticker,earnings_date,as_of) VALUES ('EVENT',?,?)",
                [DAY, DAYS[-3]])
    con.execute("INSERT INTO macro_signals VALUES ('breadth_pct_200',?,70,?)", [DAYS[-2], DAYS[-2]])
    con.execute("INSERT INTO corporate_actions (ticker,ex_date,kind,value) "
                "VALUES ('EFA',?,'dividend',1)", [DAYS[-12]])
    for book, _, _ in BOOKS:
        con.execute("INSERT INTO sim_fills (portfolio_id,ticker,side,fill_date,qty) "
                    "VALUES (?,'HELD','buy',?,1)", [book, DAYS[-80]])
        con.execute("INSERT INTO sim_positions VALUES (?,'HELD',1,100)", [book])
        con.execute("INSERT INTO sim_equity VALUES (?,?,100000,99000,1)", [book, DAYS[-2]])


def _future(con, price, entrant):
    names = ("SPY", "BIL", "RISE", "EVENT", "HELD", entrant)
    for i, name in enumerate(names, start=1):
        insert_bars(con, name, [NEXT], open_=price * i, close=price * i)
    con.execute("INSERT INTO universe_snapshot (snapshot_date,ticker,active,liquid,etf) "
                "VALUES (?,?,true,true,false)", [NEXT, entrant])
    con.execute("INSERT INTO screen_results (run_date,ticker,rs_rank,passes_template) "
                "VALUES (?,?,100,true)", [NEXT, entrant])
    con.execute("INSERT INTO fundamentals (ticker,as_of,market_cap,sector,quote_type) "
                "VALUES (?,?,?,?,'EQUITY')", [entrant, NEXT, price, entrant])
    # Old reference date, but the feature was not available by the close.
    con.execute("INSERT INTO earnings_calendar (ticker,earnings_date,as_of) "
                "VALUES ('RISE',?,?)", [DAY, NEXT])
    con.execute("INSERT INTO macro_signals VALUES ('breadth_pct_200',?,?,?)", [DAY, price, NEXT])
    con.execute("INSERT INTO corporate_actions (ticker,ex_date,kind,value) "
                "VALUES ('BIL',?,'dividend',?)", [NEXT, price])
    con.execute("INSERT INTO sim_equity SELECT portfolio_id,?,?,0,0 FROM sim_positions",
                [NEXT, price])


@pytest.fixture(scope="module")
def strategy_worlds(tmp_path_factory):
    with ExitStack() as stack:
        worlds = []
        for extra in (None, (1, "NEW"), (9000, "OTHER")):
            con = stack.enter_context(duckdb.connect(":memory:"))
            con.execute("SET threads=1")
            _plant(con)
            if extra is not None:
                _future(con, *extra)
            worlds.append(con)
        root = tmp_path_factory.mktemp("synthetic-agent-gates")
        for book, _, params in BOOKS:
            if params.get("agent_gate"):
                (root / book).mkdir()
                (root / book / f"gate-{NEXT}.json").write_text(json.dumps({
                    "date": str(NEXT), "decisions": [{"ticker": "EVENT", "action": "veto"}]}))
        yield worlds, root


def _orders(con, book, strategy, params, *, day=DAY):
    view = PortfolioView(book, dict(params), 100_000, {"HELD": 1}, 100_100)
    return get_strategy(strategy).generate_orders(con, view, day)


def _bytes(orders):
    return json.dumps([asdict(order) for order in orders], sort_keys=True, default=str,
                      separators=(",", ":"), allow_nan=False).encode()


@pytest.mark.parametrize("book,strategy,params", BOOKS, ids=[book for book, _, _ in BOOKS])
def test_strategy_decision_bytes_ignore_later_market_rows(strategy_worlds, monkeypatch, book, strategy, params):
    worlds, future_gates = strategy_worlds
    monkeypatch.setattr(base, "AGENTS_DIR", None)
    control = _orders(worlds[0], book, strategy, params)
    if strategy in {"discretionary", "agent_only_policy"}:
        assert control == []
    else:
        assert any(o.side == "buy" for o in control)
        assert all(o.signal_date == DAY and o.qty > 0 for o in control)
    monkeypatch.setattr(base, "AGENTS_DIR", future_gates)
    for con in worlds[1:]:
        assert _bytes(_orders(con, book, strategy, params)) == _bytes(control)
        with calendar.replay_price_cache(con):
            assert _bytes(_orders(con, book, strategy, params)) == _bytes(control)


def test_changed_future_is_visible_only_when_the_decision_advances(strategy_worlds):
    from sim.strategies.macro_composite import latest

    worlds, _ = strategy_worlds
    a, b = worlds[1:]
    assert latest(a, "breadth_pct_200", DAY) == latest(b, "breadth_pct_200", DAY)
    assert latest(a, "breadth_pct_200", NEXT) != latest(b, "breadth_pct_200", NEXT)
    assert _bytes(_orders(a, "control", "ew_benchmark", {}, day=NEXT)) != _bytes(
        _orders(b, "control", "ew_benchmark", {}, day=NEXT))


def test_operational_replay_rejects_future_book_fills_before_any_strategy():
    with duckdb.connect(":memory:") as con:
        _plant(con)
        con.execute(settle.SETTLEMENTS_DDL)
        con.execute("INSERT INTO portfolios (id,strategy,active) VALUES ('mr_overlay','mr_overlay',true)")
        con.execute("INSERT INTO sim_equity VALUES ('mr_overlay',?,100100,100000,1)", [DAY])
        assert session_replay.checkpoint(con, DAY) == DAY
        con.execute("INSERT INTO sim_fills (portfolio_id,ticker,side,qty,fill_date) "
                    "VALUES ('mr_overlay','HELD','sell',1,?)", [NEXT])
        with pytest.raises(ValueError, match="future sim_fills"):
            session_replay.checkpoint(con, DAY)
