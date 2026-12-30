"""Run explicitly with pytest to compare synthetic newest-session evidence with the public projection."""
from datetime import date

import duckdb
import pytest

from engine import verify_prices
from engine.lib import db
from server import market_health
from tests.test_verify_prices import _source_with


@pytest.mark.parametrize("current_names", [0, 1, 2])
def test_projected_status_discloses_newest_session_coverage(tmp_path, monkeypatch, current_names):
    tickers = ["AAA", "BBB"]
    days = [date(2024, 1, 2), date(2024, 1, 3)]
    monkeypatch.setattr(verify_prices, "PER_NAME_SLEEP", 0)
    monkeypatch.setattr(
        verify_prices, "fetch_nasdaq_history",
        lambda ticker, **kw: _source_with(
            days if ticker in tickers[:current_names] else days[:-1]
        )(ticker, **kw),
    )
    with duckdb.connect(":memory:") as con:
        db.init_schema(con)
        for ticker in tickers:
            con.execute("INSERT INTO universe(ticker,etf) VALUES (?,FALSE)", [ticker])
            con.executemany("INSERT INTO prices(ticker,date,open,high,low,close,volume) "
                            "VALUES (?,?,10,11,9,10,100)", [(ticker, d) for d in days])
        summary = verify_prices.run({"tickers": tickers, "sessions": 2}, con,
                                    tmp_path / "meta.json", free_sources_db=tmp_path / "absent")
    assert summary["newest_session"]["names_compared"] == current_names
    assert summary["names_checked"] == len(tickers)
    nightly = market_health.price_verification({"price_verify": summary}, days[-1], None)
    weekly = market_health.full_universe_verification({"price_verify_full": summary}, days[-1])
    print("compared", current_names, "of 2; producer", summary["newest_session"]["status"],
          "; public nightly", nightly["status"], "; public weekly", weekly["status"])
    assert [nightly["status"] == "current", weekly["status"] == "current"] == [
        current_names == len(tickers), current_names == len(tickers),
    ]
