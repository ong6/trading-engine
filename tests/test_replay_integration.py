"""Decision-time market views must obey the same accounting and recovery contracts."""
from datetime import date, datetime, time, timedelta

import pytest

from engine import screen
from engine.accounts import actions as account_actions
from engine.lib import db
from sim import portfolio, session_replay
from tests.test_replay_asof import DAY, LATER, full_market, plant, seed_entitlement


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("rerun", [True, False], ids=["correction", "nightly-retry"])
def test_historical_directory_does_not_authorize_a_superseded_correction(tmp_path, existing, rerun):
    path = tmp_path / "prices.db"
    plant(path, later=True)
    if existing:
        assert screen.run(str(path), tmp_path, DAY.isoformat(), rerun=True) == 0
        with db.connect(path, read_only=True) as con:
            names = {r[0] for r in con.execute("SELECT ticker FROM screen_results").fetchall()}
        assert {"GONE", "OLD", "THIN"} <= names and not names & {"RENAMED", "IPO"}
    with db.connect(path) as con:
        con.execute("INSERT INTO screen_results (run_date,ticker) VALUES (?,'NEW')", [LATER])
        before = con.execute("SELECT * FROM screen_results ORDER BY ALL").fetchall()
    latest = tmp_path / "screens" / "latest.md"
    latest.parent.mkdir(exist_ok=True)
    latest.write_text("later published screen\n")
    assert screen.run(str(path), tmp_path, DAY.isoformat(), rerun=rerun, skip_if_done=not rerun) == 1
    assert latest.read_text() == "later published screen\n"
    with db.connect(path, read_only=True) as con:
        assert con.execute("SELECT * FROM screen_results ORDER BY ALL").fetchall() == before


def test_replay_refuses_an_infinite_watermark_without_advancing_any_book(tmp_path):
    capture, work = tmp_path / "capture.db", tmp_path / "book.db"
    plant(capture, later=False)
    with db.connect(capture) as con:
        full_market(con)
        con.execute("INSERT INTO split_adjustments (ticker,ex_date,ratio,outcome,applied_at) "
                    "VALUES ('A',?,2,'noop_pre_history',?),('B',?,?,'noop_pre_history',?)",
                    [DAY, DAY, DAY, float("inf"), DAY])
    plant(work, later=False)
    with db.connect(work) as con:
        session_replay.bind_market(con, capture, DAY)
        with pytest.raises(ValueError, match="ratio"):
            session_replay.advance_share_basis(con, DAY)
        assert con.execute("SELECT * FROM split_adjustments").fetchall() == []


@pytest.mark.parametrize("kind", ["split", "dividend"])
def test_legacy_capture_cannot_reintroduce_an_infinite_provider_action(tmp_path, kind):
    capture = tmp_path / "capture.db"
    plant(capture, later=False)
    with db.connect(capture) as con:
        full_market(con)
        con.execute("INSERT INTO corporate_actions VALUES ('OLD',?,?,?,'yfinance',?)",
                    [DAY, kind, float("inf"), DAY])
    with db.connect(tmp_path / "book.db") as con:
        with pytest.raises(ValueError, match="corporate_actions"):
            session_replay.bind_market(con, capture, DAY)


@pytest.mark.parametrize("reader", ["league", "account"])
@pytest.mark.parametrize("quote_hour,source,quoted_dps", [
    (20, "yfinance", 1), (12, "yfinance", 2), (20, "other", 2),
])
def test_captured_dividend_quote_uses_only_its_own_effective_split(
    tmp_path, reader, quote_hour, source, quoted_dps,
):
    capture, work = tmp_path / "capture.db", tmp_path / "book.db"
    ex = DAY - timedelta(days=3)
    plant(capture, later=False)
    with db.connect(capture) as con:
        full_market(con)
        con.execute("INSERT INTO corporate_actions VALUES "
                    "('GONE',?,'split',2,?,?),('GONE',?,'dividend',?,'yfinance',?)",
                    [DAY, source, DAY, ex, quoted_dps, datetime.combine(DAY, time(quote_hour))])
    plant(work, later=False)
    with db.connect(work) as con:
        full_market(con)
        seed_entitlement(con)
        # A conflicting local quote must never enter either payment calculation.
        con.execute("INSERT INTO corporate_actions VALUES ('GONE',?,'dividend',7,'yfinance',?)",
                    [ex, LATER])
        session_replay.bind_market(con, capture, DAY)
        for _ in range(2):
            if reader == "account":
                account_actions.credit_dividends(con, "book", ex, datetime.combine(DAY, time(23)))
            else:
                portfolio.credit_dividends(con, DAY)
            assert con.execute("SELECT qty,dps,amount FROM sim_dividends").fetchall() == [(10, 2, 20)]


@pytest.mark.parametrize("legacy_capture", [False, True])
def test_restore_and_replay_read_the_same_generation(tmp_path, monkeypatch, legacy_capture):
    from engine.lib.snapshots import pin_latest_generation
    from tests.test_publish_snapshot import NOW, _repo
    from tests.test_store_format import _format
    from tools import backup_database, publish_snapshot

    root, source = _repo(tmp_path, cold=True)
    day = date(2026, 10, 1)
    with db.connect(source) as con:
        con.execute("UPDATE prices SET high=1.25,fetched_at=?", [day])
        con.execute("INSERT INTO universe (ticker,active,liquid) VALUES ('SPY',true,true)")
        con.execute("INSERT INTO universe_snapshot SELECT ?,ticker,name,exchange,etf,member,"
                    "active,liquid FROM universe", [day])
    with monkeypatch.context() as m:
        if legacy_capture:
            m.setattr(publish_snapshot, "DUCKDB_STORAGE_VERSION", "v1.0.0")
        publish_snapshot.publish_snapshot(root, source, now=NOW)
    restored = tmp_path / "offline" / "book.db"
    restored.parent.mkdir()
    with pin_latest_generation(source) as info:
        assert _format(info.path) == (64 if legacy_capture else 68)
        assert backup_database._restore_generation(info, restored) == info.source_snapshot
        assert _format(restored) == 68
        with db.connect(restored) as con:
            assert con.execute("SELECT response_body FROM source_response_receipts").fetchone() == (
                bytes(range(3)),)
            con.execute("UPDATE universe SET liquid=false WHERE ticker='SPY'")
            session_replay.bind_market(con, info.path, day)
            session_replay.advance_share_basis(con, day)
            assert con.execute("SELECT ticker FROM universe WHERE liquid").fetchall() == [("SPY",)]
        with db.connect(restored, read_only=True) as con:
            assert con.execute("SELECT liquid FROM universe").fetchone() == (False,)
