"""A book-local hold and a single sourced denominator for a captured action."""
from __future__ import annotations

import json
from datetime import date

from engine.lib import db
from engine.lib.util import table_exists
from engine.money import halts
from engine.paper_accounts import AccountRefused
from sim import nyse
from sim.schema import portfolio_account, set_portfolio_account

HOLD = "halt_dividend_units"
RELEASE = "dividend_units_released"
SOURCE = "dividend_units_sourced"
BASES = ("per-old-share", "per-new-share")


class MissingUnits(ValueError):
    def __init__(self, fact):
        self.fact = fact
        super().__init__(f"ambiguous same-day dividend units: {fact['ticker']} {fact['ex_date']}")


def holds(con):
    if not table_exists(con, "account_events"):
        return {}
    rows = con.execute(
        "SELECT DISTINCT ON (portfolio_id) portfolio_id,kind,payload FROM account_events "
        "WHERE kind IN (?,?) ORDER BY portfolio_id,id DESC", [HOLD, RELEASE],
    ).fetchall()
    return {book: json.loads(payload) for book, kind, payload in rows if kind == HOLD}


def park(con, book, exc, session, now):
    last = con.execute("SELECT max(date) FROM sim_equity WHERE portfolio_id=?", [book]).fetchone()[0]
    prior = holds(con).get(book)
    frontier = con.execute("SELECT max(e.date) FROM sim_equity e JOIN portfolios p ON p.id=e.portfolio_id "
                           "WHERE p.active").fetchone()[0] if not prior else None
    detail = {**exc.fact, "checkpoint": last.isoformat() if last else None,
              "session": prior["session"] if prior else session.isoformat(),
              "frontier": prior["frontier"] if prior else frontier.isoformat() if frontier else None,
              "attempted_through": session.isoformat(), "reason_code": HOLD}
    if portfolio_account(con, book)["status"] == "active":
        halts.halt_account(con, book, HOLD, detail=detail, now=now)
    else:
        # A data hold must not replace a pre-existing risk halt or retirement.
        halts.record_event(con, book, HOLD, detail, now=now)
    return detail


def check_anchor(con, book, last, hold, *, retry=False):
    session = date.fromisoformat(hold["session"])
    settings = portfolio_account(con, book)
    if (hold["reason_code"] != HOLD or settings["engine"] != "account"
            or settings["status"] not in {"halted", "retiring"}
            or last is None or hold["checkpoint"] != last.isoformat()
            or session not in (last, nyse.next_session(last))
            or date.fromisoformat(hold["frontier"]) > nyse.next_session(last)
            or date.fromisoformat(hold["ex_date"]) > date.fromisoformat(hold["attempted_through"])):
        raise ValueError(f"dividend hold does not explain checkpoint: {book}")
    if not retry and con.execute(
        "SELECT 1 FROM account_events WHERE portfolio_id=? "
        "AND kind IN ('verification_mismatch','reconciliation_mismatch','halt_reconciliation') AND id>("
        "SELECT min(id) FROM account_events WHERE portfolio_id=? AND kind=? AND id>("
        "SELECT coalesce(max(id),0) FROM account_events WHERE portfolio_id=? AND kind=?))",
        [book, book, HOLD, book, RELEASE],
    ).fetchone():
        raise ValueError(f"another failure after dividend hold at checkpoint: {book}")


def answers(con, now=None):
    by_day = {}
    if not table_exists(con, "audit_log"):
        return by_day
    cutoff = " AND ts<=?" if now is not None else ""
    for (raw,) in con.execute("SELECT payload FROM audit_log WHERE actor='accounts' AND action=?" + cutoff,
                              [SOURCE, now] if cutoff else [SOURCE]).fetchall():
        answer = json.loads(raw)
        tickers = by_day.setdefault(date.fromisoformat(answer["ex_date"]), {})
        if answer["ticker"] in tickers:
            raise ValueError("conflicting dividend unit receipts")
        tickers[answer["ticker"]] = answer
    return by_day


def captured_fact(con, ticker, day, factor, now):
    row = con.execute(
        "SELECT d.value,d.source,s.value,s.source FROM corporate_actions d "
        "JOIN corporate_actions s USING(ticker,ex_date) WHERE d.ticker=? AND d.ex_date=? "
        "AND d.kind='dividend' AND s.kind='split' AND (d.fetched_at IS NULL OR d.fetched_at<=?) "
        "AND (s.fetched_at IS NULL OR s.fetched_at<=?)", [ticker, day, now, now],
    ).fetchone()
    if not row:
        raise AccountRefused("dividend hold no longer matches captured action")
    dividend, source, ratio, split_source = row
    return dict(ticker=ticker, ex_date=day.isoformat(), dividend=dividend, dividend_source=source,
                split_ratio=ratio, split_source=split_source, later_quote_factor=factor)


def per_old_share_factor(fact, answer):
    if answer is None:
        raise MissingUnits(fact)
    if (answer["fact"] != fact or answer["basis"] not in BASES
            or not answer["source"].strip()):
        raise ValueError("sourced dividend units do not match captured action")
    return fact["split_ratio"] if answer["basis"] == "per-new-share" else 1.


def resolve(con, ticker, day, basis, source, *, now, short_con):
    """Bind the source once; each book's release commits only with its verified fold."""
    from engine import market_date
    from engine.accounts import settle

    if basis not in BASES or not isinstance(source, str) or not source.strip():
        raise AccountRefused("dividend units require a basis and a nonblank source reference")
    with db.transaction(con):
        if ticker in answers(con).get(day, {}):
            raise AccountRefused("dividend units already sourced")
        matched = {book: hold for book, hold in holds(con).items()
                   if (hold["ticker"], hold["ex_date"]) == (ticker, day.isoformat())}
        if not matched:
            raise AccountRefused("no matching dividend unit hold")
        from sim.portfolio import dividend_quote_splits

        factor = 1.
        for symbol, _, _, ratio in dividend_quote_splits(con, day, day, known_at=now):
            if symbol == ticker:
                factor *= ratio
        fact = captured_fact(con, ticker, day, factor, now)
        if any(any(hold[k] != v for k, v in fact.items()) for hold in matched.values()):
            raise AccountRefused("dividend hold no longer matches captured action")
        payload = dict(ticker=ticker, ex_date=day.isoformat(), fact=fact, basis=basis, source=source.strip())
        con.execute("INSERT INTO audit_log VALUES (?,'accounts',?,?)", [now, SOURCE, json.dumps(payload)])
    try:
        target = market_date.agreed_checkpoint(con, verifying=matched)
        if target is None or target < max(date.fromisoformat(h["attempted_through"]) for h in matched.values()):
            raise ValueError("peers have not completed the held session")
    except ValueError as exc:
        raise AccountRefused(f"source retained; catch-up blocked: {exc}") from exc
    result = settle.settle_session(con, target, late=True, settled_at=now, short_con=short_con,
                                   only_accounts=matched)
    return {"released": result["completed"], "held": result["held"], "errors": result["errors"]}


def release_for_fold(con, book, hold, now):
    # Do not use an owner risk resume: that would reset the drawdown anchor.
    reason = con.execute("SELECT halt_reason FROM account_state WHERE portfolio_id=?", [book]).fetchone()
    if reason == (HOLD,) and portfolio_account(con, book)["status"] == "halted":
        set_portfolio_account(con, book, status="active", updated_at=now)
        con.execute("UPDATE account_state SET halted_at=NULL,halt_reason=NULL,updated_at=? "
                    "WHERE portfolio_id=?", [now, book])
    halts.record_event(con, book, RELEASE, hold, now=now)
