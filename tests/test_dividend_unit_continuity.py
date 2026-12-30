"""A sourced denominator, not a fabricated checkpoint, releases a held book."""
from datetime import datetime, timezone

import pytest

from engine import market_date
from engine.accounts import cli, service
from engine.lib import db
from engine.paper_accounts import AccountRefused, _activation_checkpoint
from server import account_read_models
from sim import league, nyse
from sim.schema import portfolio_account
from tests.conftest import PRICES_DDL, insert_bars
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


def _books(con, *, second_ticker=False):
    db.init_actions_schema(con)
    _account(con, "affected")
    _account(con, "other")
    _portfolio(con, "league", PRIOR)
    _daily(con, "XYZ", open_=50, close=50)
    _historical_fill(con, "affected", "XYZ", "buy", 10, 100, PRIOR, 90)
    if second_ticker:
        _daily(con, "ABC", open_=50, close=50)
        _historical_fill(con, "affected", "ABC", "buy", 3, 100, PRIOR, 91)
    assert not _settle(con, PRIOR)["errors"]
    con.execute("UPDATE portfolios SET strategy='discretionary' WHERE id='league'")
    con.execute("INSERT INTO sim_equity VALUES ('league',?,10000,10000,0)", [PRIOR])
    con.execute("INSERT INTO corporate_actions VALUES ('XYZ',?,'split',2,'yfinance',?),"
                "('XYZ',?,'dividend',2,'yfinance',?)", [DAY, SETTLED_AT, DAY, SETTLED_AT])


def _night(con, day, tmp_path):
    market_date.validate_league_continuity(con, day)
    return league.step(con, day, tmp_path, rerun=False)


def _answer(con, basis="per-old-share", source="Issuer notice, section 2", *, ticker="XYZ", ex_date=DAY):
    args = cli._parser().parse_args(["resolve-dividend-units", ticker, str(ex_date),
                                     "--basis", basis, "--source", source])
    return cli._execute(args, con, datetime.now(timezone.utc))


@pytest.mark.parametrize("basis,amount", [("per-old-share", 20), ("per-new-share", 40)])
def test_next_night_can_advance_and_recovery_pays_once(con, tmp_path, caplog, basis, amount):
    from tools.ops_digest import classify

    _books(con)
    assert _night(con, DAY, tmp_path) == 0
    assert portfolio_account(con, "affected")["status"] == "halted"
    assert not con.execute("SELECT * FROM sim_dividends").fetchall()
    hold = account_read_models.account(con, "affected")["dividend_unit_hold"]
    assert (hold["ticker"], hold["ex_date"], hold["checkpoint"]) == ("XYZ", str(DAY), str(PRIOR))
    with pytest.raises(AccountRefused, match="dividend"):
        service.resume(con, "affected", resumed_by="owner")
    end = DAY
    for _ in range(2):
        end = nyse.next_session(end)
        caplog.clear()
        insert_bars(con, "XYZ", [end], open_=50, close=50)
        assert _night(con, end, tmp_path) == 0
        assert _activation_checkpoint(con, end)
        assert any(classify(line) == "warn" and "affected" in line and "XYZ" in line
                   and str(DAY) in line for line in caplog.messages)
        assert dict(con.execute("SELECT portfolio_id,max(date) FROM sim_equity GROUP BY 1").fetchall()
                    ) == {"affected": PRIOR, "league": end, "other": end}
    with pytest.raises(AccountRefused, match="source"):
        _answer(con, basis, "  ")
    answer = _answer(con, basis)
    assert answer == {"released": ["affected"], "errors": {}, "held": {}}
    assert portfolio_account(con, "affected")["status"] == "active"
    assert not account_read_models.account(con, "affected").get("dividend_unit_hold")
    market_date.validate_league_continuity(con, nyse.next_session(end))
    assert not _settle(con, end, settled_at=datetime.now(timezone.utc))["errors"]
    assert con.execute("SELECT qty,amount FROM sim_dividends").fetchall() == [(10, amount)]
    assert con.execute("SELECT cash FROM portfolios WHERE id='affected'").fetchone() == (49_000 + amount,)
    for repeated in ("per-old-share", "per-new-share"):
        with pytest.raises(AccountRefused, match="already"):
            _answer(con, repeated)


def test_other_halt_or_changed_checkpoint_is_not_exempt(con, tmp_path):
    _books(con)
    _night(con, DAY, tmp_path)
    service.halt(con, "other")
    con.execute("DELETE FROM sim_equity WHERE portfolio_id='other' AND date=?", [DAY])
    with pytest.raises(ValueError, match="checkpoints disagree"):
        market_date.validate_league_continuity(con, nyse.next_session(DAY))
    con.execute("INSERT INTO sim_equity VALUES ('other',?,50000,50000,0)", [DAY])
    con.execute("UPDATE sim_equity SET date=? WHERE portfolio_id='affected'", [nyse.next_session(DAY)])
    with pytest.raises(ValueError, match="checkpoint"):
        market_date.validate_league_continuity(con, nyse.next_session(DAY))


def test_waiting_for_units_does_not_hide_a_corrupt_frozen_balance(con, tmp_path):
    _books(con)
    assert _night(con, DAY, tmp_path) == 0
    con.execute("UPDATE portfolios SET cash=cash+1 WHERE id='affected'")
    end = nyse.next_session(DAY)
    insert_bars(con, "XYZ", [end], open_=50, close=50)
    assert _night(con, end, tmp_path) != 0
    assert con.execute("SELECT max(date) FROM sim_equity WHERE portfolio_id='affected'").fetchone() == (PRIOR,)
    with pytest.raises(ValueError, match="another failure"):
        market_date.validate_league_continuity(con, nyse.next_session(end))


def test_legacy_collision_rolls_back_the_shared_step(con, tmp_path):
    _books(con)
    _historical_fill(con, "league", "XYZ", "buy", 10, 100, PRIOR, 91)
    with pytest.raises(ValueError, match="ambiguous same-day dividend units: XYZ"):
        _night(con, DAY, tmp_path)
    assert not con.execute("SELECT * FROM sim_equity WHERE date=?", [DAY]).fetchall()
    assert not con.execute("SELECT * FROM sim_dividends").fetchall()


def test_changed_fact_is_refused_and_manual_risk_halt_is_not_released(con, tmp_path):
    _books(con)
    assert _night(con, DAY, tmp_path) == 0
    service.halt(con, "affected", note="independent manual hold")
    con.execute("UPDATE corporate_actions SET value=3 WHERE kind='split'")
    with pytest.raises(AccountRefused, match="no longer matches"):
        _answer(con)
    assert not con.execute("SELECT 1 FROM audit_log WHERE action='dividend_units_sourced'").fetchone()
    con.execute("UPDATE corporate_actions SET value=2 WHERE kind='split'")
    assert _answer(con)["released"] == ["affected"]
    account = account_read_models.account(con, "affected")
    assert account["dividend_unit_hold"] is None
    assert (account["status"], account["halt"]["reason"]) == ("halted", "halt_manual")


def test_next_missing_basis_during_catch_up_keeps_the_original_checkpoint(con, tmp_path):
    _books(con)
    end = nyse.next_session(DAY)
    insert_bars(con, "XYZ", [end], open_=25, close=25)
    assert _night(con, DAY, tmp_path) == 0
    con.execute("INSERT INTO corporate_actions VALUES ('XYZ',?,'split',2,'issuer',?),"
                "('XYZ',?,'dividend',1,'issuer',?)", [end, SETTLED_AT, end, SETTLED_AT])
    assert _night(con, end, tmp_path) == 0
    result = _answer(con)
    assert result["held"]["affected"]["ex_date"] == str(end)
    assert not con.execute("SELECT * FROM sim_dividends").fetchall()
    market_date.validate_league_continuity(con, nyse.next_session(end))
    assert _answer(con, ex_date=end)["released"] == ["affected"]
    assert con.execute("SELECT ex_date,amount FROM sim_dividends ORDER BY ex_date").fetchall() == [
        (DAY, 20), (end, 20)]


def test_captured_ratio_must_agree_with_books_recorded_split(con, tmp_path):
    _books(con)
    con.execute("DELETE FROM corporate_actions WHERE kind='dividend'")
    assert _night(con, DAY, tmp_path) == 0
    con.execute("UPDATE corporate_actions SET value=4 WHERE kind='split'")
    con.execute("INSERT INTO corporate_actions VALUES ('XYZ',?,'dividend',2,'yfinance',?)",
                [DAY, SETTLED_AT])
    result = _settle(con, DAY, late=True)
    assert "recorded split" in result["errors"]["affected"]["message"]
    assert not result["held"]
    with pytest.raises(AccountRefused):
        _answer(con, "per-new-share")
    assert not con.execute("SELECT * FROM sim_dividends").fetchall()


@pytest.mark.parametrize("changed", ["split", "dividend"])
def test_missing_or_neutral_action_cannot_reverse_a_sourced_payment(con, tmp_path, changed):
    _books(con)
    assert _night(con, DAY, tmp_path) == 0
    assert _answer(con, "per-new-share")["released"] == ["affected"]
    if changed == "split":
        con.execute("UPDATE corporate_actions SET value=1 WHERE kind='split'")
    else:
        con.execute("DELETE FROM corporate_actions WHERE kind='dividend'")
    result = _settle(con, DAY, late=True, settled_at=datetime.now(timezone.utc))
    assert "no longer match" in result["errors"]["affected"]["message"]
    assert result["completed"] == ["other"]
    assert con.execute("SELECT cash FROM portfolios WHERE id='affected'").fetchone() == (49_040,)


def test_failed_recovery_stops_nightly_and_can_retry_stored_source(con, tmp_path, monkeypatch):
    from sim import settle

    _books(con)
    assert _night(con, DAY, tmp_path) == 0
    with monkeypatch.context() as patch:
        def unavailable(*args, **kwargs):
            raise RuntimeError("close-out source unavailable")
        patch.setattr(settle, "close_out_delisted", unavailable)
        assert _answer(con)["errors"]["affected"]["message"] == "close-out source unavailable"
    with pytest.raises(ValueError, match="another failure"):
        market_date.validate_league_continuity(con, nyse.next_session(DAY))
    assert not con.execute("SELECT * FROM sim_dividends").fetchall()
    result = _settle(con, DAY, late=True, settled_at=datetime.now(timezone.utc))
    assert not result["errors"]
    assert "affected" in result["completed"]
    assert account_read_models.account(con, "affected")["halt"]["reason"] == "halt_reconciliation"
    market_date.validate_league_continuity(con, nyse.next_session(DAY))


@pytest.mark.parametrize("manual", [False, True])
def test_source_can_arrive_after_an_independent_reconciliation_halt(con, tmp_path, manual):
    _books(con)
    assert _night(con, DAY, tmp_path) == 0
    if manual:
        service.halt(con, "affected", note="separate manual halt")
    service.reconcile(con, "affected", {"session_date": str(DAY), "status": "mismatch",
                      "expected_sha256": "a" * 64, "observed_sha256": "b" * 64, "detail": "unrelated"})
    with pytest.raises(ValueError, match="another failure"):
        market_date.validate_league_continuity(con, nyse.next_session(DAY))
    assert _answer(con)["released"] == ["affected"]
    assert account_read_models.account(con, "affected")["halt"]["reason"] == (
        "halt_manual" if manual else "halt_reconciliation")
    market_date.validate_league_continuity(con, nyse.next_session(DAY))


def test_second_ticker_hold_cannot_hide_reconciliation_failure(con, tmp_path):
    _books(con, second_ticker=True)
    con.execute("INSERT INTO corporate_actions SELECT * REPLACE ('ABC' AS ticker) "
                "FROM corporate_actions WHERE ticker='XYZ'")
    assert _night(con, DAY, tmp_path) == 0
    first = account_read_models.account(con, "affected")["dividend_unit_hold"]["ticker"]
    second, = {"XYZ", "ABC"} - {first}
    service.reconcile(con, "affected", {"session_date": str(DAY), "status": "mismatch",
                      "expected_sha256": "a" * 64, "observed_sha256": "b" * 64, "detail": "unrelated"})
    assert _answer(con, ticker=first)["held"]["affected"]["ticker"] == second
    assert not con.execute("SELECT 1 FROM sim_dividends").fetchone()
    with pytest.raises(ValueError, match="another failure"):
        market_date.validate_league_continuity(con, nyse.next_session(DAY))
    assert _answer(con, ticker=second)["released"] == ["affected"]
    assert account_read_models.account(con, "affected")["halt"]["reason"] == "halt_reconciliation"


def test_historical_attempt_cannot_excuse_preexisting_missing_nights(con):
    _books(con)
    end = nyse.next_session(DAY)
    con.execute("INSERT INTO sim_equity VALUES ('league',?,10000,10000,0)", [end])
    assert _settle(con, DAY)["held"]["affected"]
    with pytest.raises(ValueError, match="checkpoint"):
        market_date.validate_league_continuity(con, nyse.next_session(end))


def test_only_book_can_recover_its_blocked_session_without_inventing_a_peer(con):
    db.init_actions_schema(con)
    _account(con, "solo")
    _daily(con, "XYZ", open_=50, close=50)
    _historical_fill(con, "solo", "XYZ", "buy", 10, 100, PRIOR, 90)
    assert not _settle(con, PRIOR)["errors"]
    con.execute("INSERT INTO corporate_actions VALUES ('XYZ',?,'split',2,'issuer',?),"
                "('XYZ',?,'dividend',2,'issuer',?)", [DAY, SETTLED_AT, DAY, SETTLED_AT])
    assert _settle(con, DAY)["held"]["solo"]
    with pytest.raises(ValueError, match="peer checkpoint"):
        market_date.validate_league_continuity(con, nyse.next_session(DAY))
    assert _answer(con)["released"] == ["solo"]
    assert con.execute("SELECT max(date) FROM sim_equity").fetchone() == (DAY,)
    assert con.execute("SELECT amount FROM sim_dividends").fetchall() == [(20,)]
    market_date.validate_league_continuity(con, nyse.next_session(DAY))


def test_restart_after_source_commit_uses_same_receipt_for_long_and_short(tmp_path, monkeypatch):
    from engine.accounts import settle
    from sim.schema import init_sim_schema

    path = tmp_path / "fixture.duckdb"
    with db.connect(path) as con:
        con.execute(PRICES_DDL)
        init_sim_schema(con)
        _books(con)
        _account(con, "short-book")
        _historical_fill(con, "short-book", "XYZ", "short", 4, 100, PRIOR, 95)
        assert not _settle(con, PRIOR)["errors"]
        assert _night(con, DAY, tmp_path) == 0
        with monkeypatch.context() as patch:
            def interrupted(*args, **kwargs):
                raise KeyboardInterrupt
            patch.setattr(settle, "settle_session", interrupted)
            with pytest.raises(KeyboardInterrupt):
                _answer(con, "per-new-share")
        assert not con.execute("SELECT * FROM sim_dividends").fetchall()
    with db.connect(path) as con:
        with pytest.raises(AccountRefused, match="already"):
            _answer(con)
        # Prices may have arrived before the next league step. Recovery still
        # owes the last agreed session and must not advance independent books.
        insert_bars(con, "XYZ", [nyse.next_session(DAY)], open_=50, close=50)
        result = cli._execute(cli._parser().parse_args(["settle", "--late"]), con, datetime.now(timezone.utc))
        assert not result["held"] and not result["errors"]
        assert set(con.execute("SELECT max(date) FROM sim_equity GROUP BY portfolio_id").fetchall()) == {(DAY,)}
        assert con.execute("SELECT portfolio_id,amount FROM sim_dividends ORDER BY 1").fetchall() == [
            ("affected", 40), ("short-book", -16)]
        assert con.execute("SELECT json_extract_string(payload,'$.source') FROM audit_log "
                           "WHERE action='dividend_units_sourced'").fetchall() == [("Issuer notice, section 2",)]
