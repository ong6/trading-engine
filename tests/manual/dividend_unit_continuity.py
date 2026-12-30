"""Open release hold. Run explicitly: pytest tests/manual/dividend_unit_continuity.py."""
from engine import market_date
from engine.lib import db
from sim import nyse
from sim.schema import portfolio_account
from tests.test_accounts_settle import (
    DAY,
    PRIOR,
    SETTLED_AT,
    _account,
    _daily,
    _historical_fill,
    _settle,
)
from tests.test_league_v2 import _portfolio


def test_next_night_can_advance_after_an_unrelated_account_halts(con):
    db.init_actions_schema(con)
    _account(con, "affected")
    _account(con, "other")
    _portfolio(con, "league", PRIOR)
    _daily(con, "XYZ")
    _historical_fill(con, "affected", "XYZ", "buy", 10, 100, PRIOR, 90)
    assert not _settle(con, PRIOR)["errors"]
    # The legacy phase commits before the account fold.
    con.execute("INSERT INTO sim_equity VALUES ('league',?,10000,10000,0),('league',?,10000,10000,0)",
                [PRIOR, DAY])
    con.execute("INSERT INTO corporate_actions VALUES ('XYZ',?,'split',2,'yfinance',?),"
                "('XYZ',?,'dividend',2,'yfinance',?)", [DAY, SETTLED_AT, DAY, SETTLED_AT])
    for late in (False, True):
        result = _settle(con, DAY, late=late)
        assert result["completed"] == ["other"]
        assert "ambiguous same-day dividend units" in result["errors"]["affected"]["message"]
    assert portfolio_account(con, "affected")["status"] == "halted"
    market_date.validate_league_continuity(con, nyse.next_session(DAY))
