"""engine/actions.py — the split reconciler's adjudicator and restatement.

Synthetic series on the conftest session calendar, in-memory DuckDB. The three
regressions here are the 2026-09-02 findings: a ratio-sized ordinary move was
accepted as "the break" anywhere in the scan window (BH / ORCL / NEM), and
`_restate` scaled every open position instead of only lots opened before the
ex-date (the declared truth in sim/portfolio.rebuild_state).
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import duckdb
import pandas as pd
import pytest
from conftest import SESSIONS, insert_bars

from engine import actions, collect, repair_integrity
from engine.lib import db
from sim import corp_actions_shakedown, portfolio
from sim.schema import INITIAL_CASH, init_sim_schema

TK = "AAA"
RATIO = 1.5
EX_IDX = 20
EX = SESSIONS[EX_IDX]
PRE = 100.0                 # pre-split scale
POST = PRE / RATIO          # post-split scale (66.67)

FETCHED_BEFORE_EX = datetime.combine(SESSIONS[0], time(23, 0))          # stored pre-ex
FETCHED_AFTER_EX = datetime.combine(SESSIONS[-1] + timedelta(days=1), time(23, 0))


def test_shakedown_require_fails_explicitly():
    with pytest.raises(RuntimeError, match="proof failed"):
        corp_actions_shakedown._require(False, "proof failed")
    corp_actions_shakedown._require(True, "must not fail")


def test_shakedown_require_survives_optimized_python():
    script = """
from sim.corp_actions_shakedown import _require

try:
    _require(False, "optimized proof failure")
except RuntimeError as exc:
    if str(exc) != "optimized proof failure":
        raise
else:
    raise SystemExit("optimized Python skipped a shakedown proof failure")
"""
    subprocess.run(
        [sys.executable, "-O", "-c", script],
        check=True,
        capture_output=True,
        text=True,
    )


def test_shakedown_open_closes_connection_when_initialization_fails(monkeypatch, tmp_path):
    class Connection:
        closed = False

        def close(self):
            self.closed = True

    connection = Connection()
    monkeypatch.setattr(corp_actions_shakedown.db, "connect", lambda _path: connection)
    monkeypatch.setattr(
        corp_actions_shakedown.db,
        "init_schema",
        lambda _con: (_ for _ in ()).throw(RuntimeError("injected init failure")),
    )

    with pytest.raises(RuntimeError, match="injected init failure"):
        corp_actions_shakedown._open(tmp_path / "scratch.duckdb")
    assert connection.closed is True


@pytest.mark.parametrize("proof", ["split", "dividend"])
def test_shakedown_closes_connection_when_proof_fails(monkeypatch, tmp_path, proof):
    class Connection:
        closed = False

        def execute(self, _sql, _params=None):
            return self

        def fetchone(self):
            return (SESSIONS[0],)

        def close(self):
            self.closed = True

    connection = Connection()
    monkeypatch.setattr(corp_actions_shakedown, "_open", lambda _path: connection)

    def fail(*_args, **_kwargs):
        raise RuntimeError("injected proof failure")

    monkeypatch.setattr(corp_actions_shakedown, "carry_flat_session", fail)
    with pytest.raises(RuntimeError, match="injected proof failure"):
        if proof == "split":
            corp_actions_shakedown.arm(Path("unused"), "control", tmp_path)
        else:
            corp_actions_shakedown.dividend_arm(Path("unused"), tmp_path, {})
    assert connection.closed is True


def _run_fetch(monkeypatch, con, tmp_path, responses):
    remaining = iter(responses)
    monkeypatch.setattr(
        actions,
        "_select_universe",
        lambda _con, _params, _mode: ([("AAA", "AAA")], "test"),
    )
    monkeypatch.setattr(actions, "_fetch_actions", lambda _ticker: next(remaining))
    monkeypatch.setattr(actions, "PER_NAME_SLEEP", 0)
    monkeypatch.setattr(actions.rsc, "dir_size_gb", lambda _path, **_kwargs: 0.0)
    return actions.run(
        {"mode": "backfill"}, con, meta_path=tmp_path / "meta.json"
    )


def test_fetch_resume_retries_failed_and_preserves_attempts(monkeypatch, con, tmp_path):
    db.init_actions_schema(con)
    first = _run_fetch(monkeypatch, con, tmp_path, [None])
    assert first["failed_tickers"] == 1

    frame = pd.DataFrame(
        {"Dividends": [0.5], "Stock Splits": [0.0]},
        index=[pd.Timestamp("2026-08-01", tz="UTC")],
    )
    second = _run_fetch(monkeypatch, con, tmp_path, [frame])
    assert second["pulled_this_run"] == 1
    assert con.execute(
        "SELECT status, n_splits, n_dividends FROM actions_fetch_log "
        "ORDER BY attempted_at"
    ).fetchall() == [("failed", 0, 0), ("ok", 0, 1)]
    assert actions._already_done(con, datetime.now(timezone.utc).date()) == {"AAA"}


def test_fetch_log_validates_outcomes(con):
    db.init_actions_schema(con)
    today = datetime.now(timezone.utc).date()
    with pytest.raises(ValueError, match="invalid actions fetch status"):
        db.insert_actions_fetch_log(
            con,
            [{"ticker": "AAA", "status": "unknown", "n_splits": 0,
              "n_dividends": 0}],
            fetched_on=today,
        )
    with pytest.raises(ValueError, match="inconsistent actions fetch outcome"):
        db.insert_actions_fetch_log(
            con,
            [{"ticker": "AAA", "status": "ok", "n_splits": 0,
              "n_dividends": 0}],
            fetched_on=today,
        )
    with pytest.raises(ValueError, match="inconsistent actions fetch outcome"):
        db.insert_actions_fetch_log(
            con,
            [{"ticker": "AAA", "status": "failed", "n_splits": 1,
              "n_dividends": 0}],
            fetched_on=today,
        )
    assert con.execute("SELECT COUNT(*) FROM actions_fetch_log").fetchone() == (0,)


def test_action_and_fetch_log_checkpoint_roll_back_together(
    monkeypatch, con, tmp_path
):
    db.init_actions_schema(con)
    frame = pd.DataFrame(
        {"Dividends": [0.5], "Stock Splits": [0.0]},
        index=[pd.Timestamp("2026-08-01", tz="UTC")],
    )

    def fail_log(*_args, **_kwargs):
        raise RuntimeError("injected fetch-log failure")

    monkeypatch.setattr(db, "insert_actions_fetch_log", fail_log)
    with pytest.raises(RuntimeError, match="injected fetch-log failure"):
        _run_fetch(monkeypatch, con, tmp_path, [frame])
    assert con.execute("SELECT COUNT(*) FROM corporate_actions").fetchone() == (0,)
    assert con.execute("SELECT COUNT(*) FROM actions_fetch_log").fetchone() == (0,)


def test_legacy_fetch_log_schema_requires_explicit_migration(tmp_path):
    con = duckdb.connect(str(tmp_path / "legacy.duckdb"))
    con.execute("DROP TABLE IF EXISTS actions_fetch_log")
    con.execute(
        "CREATE TABLE actions_fetch_log (ticker VARCHAR, fetched_on DATE, "
        "n_splits INTEGER, n_dividends INTEGER, status VARCHAR, "
        "PRIMARY KEY (ticker, fetched_on))"
    )
    con.execute(
        "INSERT INTO actions_fetch_log VALUES ('AAA', '2026-09-07', 0, 0, 'failed')"
    )
    with pytest.raises(db.SchemaMigrationRequired, match="attempted_at"):
        db.init_actions_schema(con)
    assert con.execute(
        "SELECT ticker, fetched_on, n_splits, n_dividends, status "
        "FROM actions_fetch_log"
    ).fetchall() == [("AAA", datetime(2026, 9, 7).date(), 0, 0, "failed")]
    cols = {
        row[1]
        for row in con.execute("PRAGMA table_info('actions_fetch_log')").fetchall()
    }
    assert "source" not in cols and "attempted_at" not in cols
    con.close()


def test_connection_narrowed_run_releases_db_during_fetch(monkeypatch, tmp_path):
    db_path = tmp_path / "market.duckdb"
    write_con = db.connect(db_path)
    db.init_schema(write_con)
    write_con.execute(
        "INSERT INTO universe (ticker, yf_ticker, active, liquid, etf) "
        "VALUES ('AAA', 'AAA', TRUE, TRUE, FALSE)"
    )
    write_con.close()
    observed = []

    def fetch_while_reading(_ticker):
        reader = db.connect(db_path, read_only=True, wait_s=0)
        try:
            observed.append(reader.execute("SELECT COUNT(*) FROM universe").fetchone()[0])
        finally:
            reader.close()
        return pd.DataFrame()

    monkeypatch.setattr(actions, "_fetch_actions", fetch_while_reading)
    monkeypatch.setattr(actions, "PER_NAME_SLEEP", 0)
    monkeypatch.setattr(actions.rsc, "dir_size_gb", lambda _path, **_kwargs: 0.0)
    result = actions.run_connection_narrowed(
        {"mode": "backfill", "tickers": ["AAA"]},
        db_path=db_path,
        meta_path=tmp_path / "meta.json",
    )
    assert observed == [1]
    assert result["no_actions"] == 1
    check = db.connect(db_path, read_only=True)
    try:
        assert check.execute(
            "SELECT ticker, status FROM actions_fetch_log"
        ).fetchall() == [("AAA", "empty")]
    finally:
        check.close()


def test_incremental_selection_ignores_retired_book_state(con):
    db.init_schema(con)
    con.execute(
        "INSERT INTO portfolios (id, name, active, cash) VALUES "
        "('active', 'active', TRUE, 1000), ('retired', 'retired', FALSE, 1000)"
    )
    con.execute(
        "INSERT INTO sim_positions VALUES "
        "('active', 'LIVE', 1, 10), ('retired', 'ARCHIVE', 1, 10)"
    )
    con.execute(
        "INSERT INTO sim_orders (id, portfolio_id, ticker, side, qty, signal_date, status) "
        "VALUES (1, 'active', 'PENDING', 'buy', 1, '2026-09-04', 'pending'), "
        "(2, 'retired', 'OLDPEND', 'buy', 1, '2026-09-04', 'pending')"
    )
    for ticker in (*actions.CORE_ETFS, "LIVE", "ARCHIVE", "PENDING", "OLDPEND"):
        con.execute(
            "INSERT INTO universe (ticker, yf_ticker, active, liquid) "
            "VALUES (?, ?, TRUE, TRUE)",
            [ticker, ticker],
        )
        con.execute(
            "INSERT INTO prices (ticker, date, open, high, low, close, volume) "
            "VALUES (?, '2026-09-04', 10, 10, 10, 10, 1000)",
            [ticker],
        )

    pairs, source = actions._select_universe(
        con, {"top_n": 0, "rolling_slices": 0}, "incremental")

    assert {ticker for ticker, _ in pairs} == {*actions.CORE_ETFS, "LIVE", "PENDING"}
    assert source.startswith("active-held ∪ active-pending")


def test_tripwire_ignores_retired_book_state(con):
    db.init_schema(con)
    db.init_actions_schema(con)
    con.execute(
        "INSERT INTO portfolios (id, name, active, cash) VALUES "
        "('active', 'active', TRUE, 1000), ('retired', 'retired', FALSE, 1000)"
    )
    con.execute(
        "INSERT INTO sim_positions VALUES "
        "('active', 'LIVE', 1, 10), ('retired', 'ARCHIVE', 1, 10)"
    )
    for ticker in ("LIVE", "ARCHIVE"):
        con.execute(
            "INSERT INTO prices (ticker, date, open, high, low, close, volume) VALUES "
            "(?, '2026-09-03', 10, 10, 10, 10, 1000), "
            "(?, '2026-09-04', 20, 20, 20, 20, 1000)",
            [ticker, ticker],
        )

    warnings = actions.tripwire(con)

    assert len(warnings) == 1
    assert "LIVE" in warnings[0]
    assert "ARCHIVE" not in warnings[0]


def _setup(con, closes: list[float], fetched: datetime | list[datetime]) -> None:
    db.init_actions_schema(con)
    insert_bars(con, TK, SESSIONS, open_=closes, close=closes)
    fl = fetched if isinstance(fetched, list) else [fetched] * len(SESSIONS)
    # The first-stored stamp is the provenance the reconciler judges (fixtures stamp 2000-01-01).
    con.executemany("UPDATE prices SET fetched_at = ?, first_fetched_at = ? "
                    "WHERE ticker = ? AND date = ?",
                    [[f, f, TK, d] for f, d in zip(fl, SESSIONS, strict=True)])
    con.execute("INSERT INTO corporate_actions VALUES (?, ?, 'split', ?, 'yfinance', now())",
                [TK, EX, RATIO])


def _closes(con) -> dict:
    return dict(con.execute(
        "SELECT date, close FROM prices WHERE ticker = ? ORDER BY date", [TK]).fetchall())


def _verdict(con) -> tuple:
    return con.execute(
        "SELECT outcome, break_date, rows_restated FROM split_adjustments WHERE ticker = ?",
        [TK]).fetchone()


def _step(i: int, lo: float, hi: float) -> list[float]:
    """`lo` before session i, `hi` from session i on."""
    return [lo if k < i else hi for k in range(len(SESSIONS))]


# --------------------------------------------------------------------------- #
# rule 1+2: tolerance and location
# --------------------------------------------------------------------------- #
def test_rejects_earnings_drop_8_sessions_after_adjusted_ex(con):
    """Yahoo already adjusted the 3:2 split (series continuous at EX). Eight
    sessions later the stock drops 22% on earnings: 100/78 = 1.28, inside the
    old ±20% band around 1.5. Must NOT be restated (this was BH / ORCL / NEM)."""
    closes = _step(EX_IDX + 8, 100.0, 78.0)
    _setup(con, closes, FETCHED_AFTER_EX)
    before = _closes(con)
    actions.reconcile(con)
    outcome, brk, n = _verdict(con)
    assert outcome != "applied"
    assert outcome == "noop_restated"          # calm at the ex-date, no ratio match
    assert n == 0 and _closes(con) == before


def test_ratio_sized_jump_far_from_ex_is_skipped_not_applied(con):
    """An exact 1/1.5 drop 8 sessions after the ex-date matches the ratio but
    cannot be the scale break — recorded as skipped_no_break_near_ex."""
    closes = _step(EX_IDX + 8, PRE, POST)
    _setup(con, closes, FETCHED_AFTER_EX)
    before = _closes(con)
    actions.reconcile(con)
    outcome, brk, n = _verdict(con)
    assert outcome == "skipped_no_break_near_ex"
    assert brk == SESSIONS[EX_IDX + 8] and n == 0
    assert _closes(con) == before


def test_bh_shape_drop_two_sessions_before_ex_not_applied(con):
    """BH 2018: −20% two sessions before an already-adjusted ex-date. Near the
    ex-date but outside ±8% of 1.5 -> not a break."""
    closes = _step(EX_IDX - 2, 100.0, 79.9)
    _setup(con, closes, FETCHED_AFTER_EX)
    before = _closes(con)
    actions.reconcile(con)
    assert _verdict(con)[0] != "applied"
    assert _closes(con) == before


# --------------------------------------------------------------------------- #
# rule 3 + the genuine case
# --------------------------------------------------------------------------- #
def test_accepts_genuine_break_at_ex_date(con):
    closes = _step(EX_IDX, PRE, POST)
    fetched = [FETCHED_BEFORE_EX if d < EX else datetime.combine(d, time(23, 0))
               for d in SESSIONS]
    _setup(con, closes, fetched)
    actions.reconcile(con)
    outcome, brk, n = _verdict(con)
    assert outcome == "applied" and brk == EX and n == EX_IDX
    after = _closes(con)
    assert all(abs(after[d] - POST) < 1e-9 for d in SESSIONS)   # one scale now
    # idempotent: the watermark keeps it from being touched again
    actions.reconcile(con)
    assert _closes(con) == after


def test_accepts_refetch_edge_break_before_ex(con):
    """Split spotted late: the nightly 5d re-fetch put sessions EX-3.. on the new
    scale, so the break sits 3 sessions BEFORE the ex-date (BUILDLOG D3b)."""
    brk_idx = EX_IDX - 3
    closes = _step(brk_idx, PRE, POST)
    fetched = [FETCHED_BEFORE_EX if k < brk_idx else datetime.combine(EX, time(23, 0))
               for k in range(len(SESSIONS))]
    _setup(con, closes, fetched)
    actions.reconcile(con)
    outcome, brk, n = _verdict(con)
    assert outcome == "applied" and brk == SESSIONS[brk_idx] and n == brk_idx


def test_break_at_ex_but_history_fetched_after_ex_is_skipped(con):
    """Same shape as the genuine case, but every bar was stored after the ex-date:
    Yahoo had already restated them, so a 1.5 jump there is not OUR scale break."""
    closes = _step(EX_IDX, PRE, POST)
    _setup(con, closes, FETCHED_AFTER_EX)
    before = _closes(con)
    actions.reconcile(con)
    outcome, brk, n = _verdict(con)
    assert outcome == "skipped_already_adjusted" and brk == EX and n == 0
    assert _closes(con) == before


def test_adjudicate_never_widens_ambiguity_band():
    # 5:4 and 4:3 stay undecidable; 3:2 is decidable — unchanged from the original.
    import math
    assert math.log(1.25) < actions.MIN_SEPARATION_LOG
    assert math.log(1.44) <= actions.MIN_SEPARATION_LOG + 1e-12
    assert math.log(1.5) > actions.MIN_SEPARATION_LOG
    assert abs(actions.TOL_LOG - math.log(1.08)) < 1e-12


# --------------------------------------------------------------------------- #
# _restate + rebuild: positions follow the fill boundary (ex_date)
# --------------------------------------------------------------------------- #
def _fill(con, pf, side, qty, px, d, oid):
    con.execute(
        "INSERT INTO sim_orders (id, portfolio_id, ticker, side, qty, signal_date, status) "
        "VALUES (?, ?, ?, ?, ?, ?, 'filled')", [oid, pf, TK, side, qty, d - timedelta(days=1)])
    con.execute(
        "INSERT INTO sim_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, 10, 10)",
        [oid, pf, TK, side, qty, d, px, px])
    portfolio.apply_fill(con, {"portfolio_id": pf, "ticker": TK, "side": side,
                               "qty": qty, "fill_px": px})


def test_restate_leaves_post_ex_position_unscaled(con, book):
    closes = _step(EX_IDX, PRE, POST)
    fetched = [FETCHED_BEFORE_EX if d < EX else datetime.combine(d, time(23, 0))
               for d in SESSIONS]
    _setup(con, closes, fetched)
    con.execute(
        "INSERT INTO portfolios (id, name, strategy, config, created, active, cash) "
        "VALUES ('pre', 'pre', 'none', '{}', ?, TRUE, ?)", [SESSIONS[0], INITIAL_CASH])
    # 'pre' bought 60 sh at the PRE-split price before the ex-date;
    # 'test' bought 100 sh at the POST-split price two sessions after it.
    _fill(con, "pre", "buy", 60.0, PRE, SESSIONS[EX_IDX - 5], 1)
    _fill(con, book, "buy", 100.0, POST, SESSIONS[EX_IDX + 2], 2)
    # pending orders: one signalled before the ex-date, one after
    con.execute("INSERT INTO sim_orders (id, portfolio_id, ticker, side, qty, signal_date, status) "
                "VALUES (3, 'pre', ?, 'buy', 10, ?, 'pending')", [TK, SESSIONS[EX_IDX - 1]])
    con.execute("INSERT INTO sim_orders (id, portfolio_id, ticker, side, qty, signal_date, status) "
                "VALUES (4, ?, 'buy', 10, ?, 'pending')".replace("?, 'buy'", "?, ?, 'buy'"),
                [book, TK, SESSIONS[EX_IDX + 3]])

    actions.reconcile(con)
    assert _verdict(con)[0] == "applied"

    pos = {pf: (q, c) for pf, q, c in con.execute(
        "SELECT portfolio_id, qty, avg_cost FROM sim_positions WHERE ticker = ?", [TK]).fetchall()}
    assert pos[book][0] == pytest.approx(100.0)          # post-ex lot: untouched
    assert pos[book][1] == pytest.approx(POST)
    assert pos["pre"][0] == pytest.approx(90.0)          # pre-ex lot: ×1.5
    assert pos["pre"][1] == pytest.approx(POST)          # avg_cost ÷1.5, notional invariant
    cash = dict(con.execute("SELECT id, cash FROM portfolios").fetchall())
    assert cash[book] == pytest.approx(INITIAL_CASH - 100.0 * POST)
    assert cash["pre"] == pytest.approx(INITIAL_CASH - 60.0 * PRE)
    orders = dict(con.execute("SELECT id, qty FROM sim_orders WHERE status = 'pending'").fetchall())
    assert orders[3] == pytest.approx(15.0) and orders[4] == pytest.approx(10.0)

    # --rerun semantics: a rebuild reproduces exactly the same state (no silent revert)
    portfolio.rebuild_state(con)
    pos2 = {pf: (q, c) for pf, q, c in con.execute(
        "SELECT portfolio_id, qty, avg_cost FROM sim_positions WHERE ticker = ?", [TK]).fetchall()}
    for pf in pos:
        assert pos2[pf][0] == pytest.approx(pos[pf][0]) and pos2[pf][1] == pytest.approx(pos[pf][1])
    assert dict(con.execute("SELECT id, cash FROM portfolios").fetchall())[book] == pytest.approx(cash[book])


# --------------------------------------------------------------------------- #
# rev-14 (f): a split Yahoo restates late (DXJ, 3:1, ex 2026-10-09)
# --------------------------------------------------------------------------- #
SPLIT = 3.0
LATE_EX_IDX = 20
LATE_EX = SESSIONS[LATE_EX_IDX]


def _yahoo_bars(ticker: str, days: list, closes: list[float]) -> pd.DataFrame:
    """A yf.download(group_by='ticker') frame for one name: real (traded) bars."""
    frame = pd.DataFrame(
        {"Open": closes, "High": [c * 1.01 for c in closes],
         "Low": [c * 0.99 for c in closes], "Close": closes,
         "Volume": [1_000_000] * len(closes)},
        index=pd.DatetimeIndex([pd.Timestamp(d) for d in days], name="Date"),
    )
    return pd.concat({ticker: frame}, axis=1)


def _late_split_store(tmp_path, monkeypatch, *, recorded=True):
    """Store DXJ's mixed bases: the ex-date evening pull is not yet restated, the
    next night's 5-session re-fetch is, so the stored break sits 3 sessions early."""
    db_path = tmp_path / "market.duckdb"
    con = db.connect(db_path)
    db.init_schema(con)
    db.init_actions_schema(con)
    init_sim_schema(con)
    con.execute(
        "INSERT INTO universe (ticker, yf_ticker, active, liquid, backfill_done) "
        "VALUES ('DXJ', 'DXJ', TRUE, TRUE, TRUE)"
    )
    insert_bars(con, "DXJ", SESSIONS[:LATE_EX_IDX - 4], open_=180.0, close=180.0,
                high=182.0, low=178.0)
    con.execute("UPDATE prices SET fetched_at = ?", [FETCHED_BEFORE_EX])
    if recorded:
        con.execute("INSERT INTO corporate_actions VALUES ('DXJ', ?, 'split', ?, 'yfinance', now())",
                    [LATE_EX, SPLIT])
    con.close()
    nights = iter([
        # ex-date evening: Yahoo still serves the old scale before the ex-date
        _yahoo_bars("DXJ", SESSIONS[LATE_EX_IDX - 4:LATE_EX_IDX + 1], [180.0] * 4 + [60.0]),
        # next night: Yahoo has restated, the re-fetch rewrites three stored bars
        _yahoo_bars("DXJ", SESSIONS[LATE_EX_IDX - 3:LATE_EX_IDX + 2], [60.0] * 5),
    ])
    monkeypatch.setattr(collect, "_download", lambda *_args, **_kwargs: next(nights))
    monkeypatch.setattr(collect.time, "sleep", lambda _seconds: None)
    assert collect.mode_incremental(db_path, force=True) == (1, 0 if recorded else 1)
    assert collect.mode_incremental(db_path, force=True) == (1, 0 if recorded else 1)
    monkeypatch.setattr(actions, "PER_NAME_SLEEP", 0)
    monkeypatch.setattr(actions.rsc, "dir_size_gb", lambda _path, **_kwargs: 0.0)
    return db_path


def _split_actions(_yf_ticker):
    return pd.DataFrame(
        {"Dividends": [0.0], "Stock Splits": [SPLIT]},
        index=[pd.Timestamp(LATE_EX).tz_localize("America/New_York")],
    )


def test_refetch_rewrite_by_split_ratio_triggers_actions_fetch_and_restatement(
    monkeypatch, tmp_path,
):
    """DXJ is not held, pending, a core ETF or a screen leader, so the nightly
    actions fetch never asked about it; once asked, the late restatement put
    pre-break bars stored on the ex-date, so the reconciler skipped the split."""
    db_path = _late_split_store(tmp_path, monkeypatch)
    asked: list[str] = []
    monkeypatch.setattr(
        actions, "_fetch_actions", lambda yft: asked.append(yft) or _split_actions(yft)
    )

    actions.run_connection_narrowed(
        {"mode": "incremental", "top_n": 0}, db_path=db_path, meta_path=tmp_path / "m.json"
    )
    actions.run_connection_narrowed(
        {"mode": "reconcile"}, db_path=db_path, meta_path=tmp_path / "m.json"
    )

    assert asked == ["DXJ"]
    con = db.connect(db_path, read_only=True)
    try:
        assert con.execute(
            "SELECT outcome, break_date FROM split_adjustments WHERE ticker = 'DXJ'"
        ).fetchall() == [("applied", SESSIONS[LATE_EX_IDX - 3])]
        closes = [r[0] for r in con.execute(
            "SELECT close FROM prices WHERE ticker = 'DXJ' ORDER BY date").fetchall()]
    finally:
        con.close()
    assert closes == pytest.approx([60.0] * len(closes))


def test_split_like_rewrite_is_recorded_once_per_ticker_and_ordinary_restatements_are_not(con):
    db.init_actions_schema(con)
    insert_bars(con, "AAA", SESSIONS[:3], open_=90.0, close=90.0, high=91.0, low=89.0)
    insert_bars(con, "BBB", SESSIONS[:3], open_=50.0, close=50.0, high=51.0, low=49.0)
    con.execute("UPDATE prices SET fetched_at = ?", [FETCHED_BEFORE_EX])
    incoming = pd.DataFrame({
        "ticker": ["AAA", "AAA", "BBB"], "date": [SESSIONS[1], SESSIONS[2], SESSIONS[2]],
        "close": [30.0, 30.3, 51.0],
    })

    assert actions.record_split_like_rewrites(con, incoming) == ["AAA"]

    (payload,) = con.execute(
        "SELECT payload FROM audit_log WHERE actor = 'collect' "
        "AND action = 'split_like_rewrite'").fetchone()
    body = json.loads(payload)
    assert body["ticker"] == "AAA"
    assert body["dates"] == [SESSIONS[1].isoformat(), SESSIONS[2].isoformat()]
    assert body["ratio"] == pytest.approx((3.0 + 90.0 / 30.3) / 2)
    assert body["replaced_fetched_at"] == FETCHED_BEFORE_EX.isoformat()


def test_unknown_basis_is_held_in_a_store_without_the_sim_schema(tmp_path):
    db_path = tmp_path / "market.duckdb"
    con = db.connect(db_path)
    db.init_schema(con)
    insert_bars(con, "AAA", SESSIONS[:2], open_=90.0, close=90.0, high=91.0, low=89.0)
    con.close()

    collect._upsert_batch(db_path, pd.DataFrame({
        "ticker": ["AAA"], "date": [SESSIONS[1]], "open": [30.0], "high": [30.3],
        "low": [29.7], "close": [30.0], "volume": [3_000_000],
    }))

    con = db.connect(db_path, read_only=True)
    try:
        assert actions._rewrites(con) == []
        assert con.execute("SELECT reason FROM price_observation_rejects").fetchall() == [("basis_unverified",)]
        assert con.execute(
            "SELECT close FROM prices WHERE ticker = 'AAA' ORDER BY date").fetchall() == [
            (90.0,), (90.0,)]
    finally:
        con.close()


def test_late_restatement_without_rewrite_evidence_stays_skipped(monkeypatch, tmp_path):
    """The reconciler still never guesses: without the recorded rewrite the same
    stored series is `skipped_already_adjusted`, as before."""
    db_path = _late_split_store(tmp_path, monkeypatch)
    con = db.connect(db_path)
    try:
        con.execute("DELETE FROM audit_log WHERE action = 'split_like_rewrite'")
        actions.reconcile(con)
        assert con.execute(
            "SELECT outcome FROM split_adjustments WHERE ticker = 'DXJ'"
        ).fetchall() == [("skipped_already_adjusted",)]
    finally:
        con.close()


def test_rewrite_with_no_split_row_is_surfaced_for_a_human(monkeypatch, tmp_path):
    db_path = _late_split_store(tmp_path, monkeypatch, recorded=False)
    con = db.connect(db_path)
    try:
        assert con.execute("SELECT count(*) FROM price_observation_rejects WHERE reason='basis_unverified'").fetchone() == (10,)
        assert {r[0] for r in con.execute("SELECT close FROM prices").fetchall()} == {180.0}
        summary = actions.reconcile(con)
    finally:
        con.close()
    assert summary["warnings"] == 0


# --------------------------------------------------------------------------- #
# 2026-10 split-integrity gap: coverage, rule 3 provenance, liquid break scan
# --------------------------------------------------------------------------- #
def test_incremental_rotates_through_the_whole_liquid_universe(con):
    """A liquid name outside the books and the screen is still asked about: five
    consecutive runs cover every liquid name once, non-liquid names never."""
    db.init_schema(con)
    liquid = [f"L{i:02d}" for i in range(40)]
    for ticker in (*liquid, "ILLIQ"):
        con.execute("INSERT INTO universe (ticker, yf_ticker, active, liquid) "
                    "VALUES (?, ?, TRUE, ?)", [ticker, ticker, ticker != "ILLIQ"])
        insert_bars(con, ticker, SESSIONS[:1], close=10.0)
    start = SESSIONS[0]

    seen: list[str] = []
    for k in range(actions.ROLLING_SLICES):
        pairs, source = actions._select_universe(
            con, {"top_n": 0}, "incremental", start + timedelta(days=k))
        seen += [ticker for ticker, _ in pairs]
        assert source.endswith("liquid-rolling-slice")

    assert sorted(seen) == liquid       # each liquid name exactly once, ILLIQ never


def _etha_store(con, first_after_ex: bool = False) -> int:
    """ETHA 1:3 (ex 10-06): the ex-date evening pull still served the old scale,
    the next night's 5d re-fetch restated from 3 sessions before the ex-date. Each
    bar was first stored on its own evening, and restamped by every later 5d
    re-fetch, so the last old-scale bar carries the ex-date as its fetched_at."""
    db.init_actions_schema(con)
    con.execute("ALTER TABLE prices ADD COLUMN IF NOT EXISTS first_fetched_at TIMESTAMP")
    brk = EX_IDX - 3
    closes = _step(brk, 20.0, 60.0)
    insert_bars(con, TK, SESSIONS, open_=closes, close=closes,
                volume=[22_000_000 if k < brk else 7_000_000 for k in range(len(SESSIONS))])
    for k, d in enumerate(SESSIONS):
        last = SESSIONS[min(k + 4, len(SESSIONS) - 1)]
        if k < brk:
            last = min(last, EX)          # left the re-fetch window on the ex-date
        first = FETCHED_AFTER_EX if first_after_ex else datetime.combine(d, time(22, 30))
        con.execute("UPDATE prices SET fetched_at = ?, first_fetched_at = ? "
                    "WHERE ticker = ? AND date = ?",
                    [datetime.combine(last, time(22, 30)), first, TK, d])
    con.execute("INSERT INTO corporate_actions VALUES (?, ?, 'split', ?, 'yfinance', now())",
                [TK, EX, 1 / 3])
    return brk


def test_late_restatement_first_stored_before_ex_is_restated(con):
    """ETHA: the bar before the break was restamped ON the ex-date by the 5d
    re-fetch but first stored days earlier, on the old scale. Rule 3 read the
    restamp and skipped the split (skipped_already_adjusted, rows_restated 0)."""
    brk = _etha_store(con)
    actions.reconcile(con)
    outcome, brk_date, n = _verdict(con)
    assert (outcome, brk_date, n) == ("applied", SESSIONS[brk], brk)
    assert list(_closes(con).values()) == pytest.approx([60.0] * len(SESSIONS))


def test_bars_first_stored_after_ex_stay_skipped(con):
    """The guard rule 3 exists for is kept: history first stored after the
    ex-date was already restated by the source, so the jump is not ours."""
    _etha_store(con, first_after_ex=True)
    before = _closes(con)
    actions.reconcile(con)
    assert _verdict(con)[0] == "skipped_already_adjusted"
    assert _closes(con) == before


def test_bar_already_restated_before_the_break_is_not_divided_again(con):
    """WLFC 3:1 (ex 07-21): the ex-date re-fetch stored 07-15 restated, the next
    nights stored 07-16..07-17 on the old scale again, and the reconciler divided
    every bar before the 07-20 break, 07-15 included: 23.00 between 72.33 and
    65.33, a third basis. The island is left as stored and the series is one basis."""
    db.init_actions_schema(con)
    con.execute("ALTER TABLE prices ADD COLUMN IF NOT EXISTS first_fetched_at TIMESTAMP")
    brk, island = EX_IDX - 1, EX_IDX - 4
    closes = [300.0 if k < brk and k != island else 100.0 for k in range(len(SESSIONS))]
    insert_bars(con, TK, SESSIONS, open_=closes, close=closes)
    for k, d in enumerate(SESSIONS):
        first = EX if k == island else datetime.combine(d, time(22, 30))
        con.execute("UPDATE prices SET fetched_at = ?, first_fetched_at = ? "
                    "WHERE ticker = ? AND date = ?",
                    [datetime.combine(d, time(22, 30)), first, TK, d])
    con.execute("INSERT INTO corporate_actions VALUES (?, ?, 'split', 3.0, 'yfinance', now())",
                [TK, EX])

    actions.reconcile(con)

    assert _verdict(con) == ("applied", SESSIONS[brk], brk - 1)
    assert list(_closes(con).values()) == pytest.approx([100.0] * len(SESSIONS))
    (payload,) = con.execute("SELECT payload FROM audit_log WHERE action = 'split_restated'"
                             ).fetchone()
    assert json.loads(payload)["kept_on_new_scale"] == [SESSIONS[island].isoformat()]


def test_new_scale_island_needs_both_edges_within_five_sessions():
    def islands(closes):
        return actions.new_scale_islands(list(zip(SESSIONS[:len(closes)], closes,
                                                  strict=True)), 3.0)

    assert islands([300.0, 300.0, 100.0, 100.0, 300.0, 300.0]) == SESSIONS[2:4]
    assert islands([300.0] + [100.0] * 6 + [300.0]) == []
    # a real one-way move of the ratio's size is not an island
    assert islands([300.0, 100.0, 100.0]) == []


def _liquid(con, ticker: str, closes: list[float], volumes: list[int]) -> None:
    con.execute("INSERT INTO universe (ticker, yf_ticker, active, liquid) "
                "VALUES (?, ?, TRUE, TRUE)", [ticker, ticker])
    days = SESSIONS[-len(closes):]
    insert_bars(con, ticker, days, open_=closes, close=closes, volume=volumes)


def _quarantine(con) -> dict:
    return dict(con.execute(
        "SELECT ticker, reason FROM price_quarantine WHERE status = 'active'").fetchall())


def test_break_scan_quarantines_unrecorded_liquid_split_and_glitch(con):
    """IESC (2:1, no split row), ETHA (1:3, split row skipped), MNST (one bar
    at half price) are quarantined. A real 50% drop with flat volume, a split
    the reconciler restated, and calm names are not."""
    db.init_schema(con)
    db.init_actions_schema(con)
    flat = [1_000_000] * 12
    _liquid(con, "IESC", [685.0] * 6 + [324.0] * 6, [1_000_000] * 6 + [2_100_000] * 6)
    _liquid(con, "ETHA", [20.0] * 6 + [60.0] * 6, [22_000_000] * 6 + [7_000_000] * 6)
    _liquid(con, "MNST", [70.0] * 6 + [35.0] + [70.0] * 5, flat)
    _liquid(con, "CRASH", [50.0] * 6 + [25.0] * 6, flat)
    _liquid(con, "PEND", [90.0] * 6 + [30.0] * 6, [1_000_000] * 6 + [3_000_000] * 6)
    _liquid(con, "CALM", [10.0] * 12, flat)
    brk = SESSIONS[-6]
    con.execute("INSERT INTO corporate_actions VALUES "
                "('ETHA', ?, 'split', ?, 'yfinance', now()), "
                "('PEND', ?, 'split', 3, 'yfinance', now())", [brk, 1 / 3, brk])
    con.execute("INSERT INTO split_adjustments (ticker, ex_date, ratio, outcome, observed, "
                "break_date, rows_restated, applied_at) VALUES "
                "('ETHA', ?, ?, 'skipped_already_adjusted', 0.33, ?, 0, now())",
                [brk, 1 / 3, brk])

    warns = actions.scan_breaks(con)

    assert _quarantine(con) == {"IESC": actions.QUARANTINE_SPLIT,
                                "ETHA": actions.QUARANTINE_SPLIT,
                                "MNST": actions.QUARANTINE_GLITCH}
    assert len(warns) == 3
    assert con.execute("SELECT COUNT(*) FROM audit_log WHERE actor = 'price_quarantine' "
                       "AND action = 'activate'").fetchone()[0] == 3
    # Idempotent, and a human's later resolution is not overridden.
    from engine import price_quarantine
    price_quarantine.resolve_quarantine(con, "IESC", resolution="real move, checked")
    assert len(actions.scan_breaks(con)) == 2
    assert set(_quarantine(con)) == {"ETHA", "MNST"}


def test_reconcile_restating_the_split_clears_the_scan_quarantine(con):
    db.init_schema(con)
    db.init_actions_schema(con)
    _liquid(con, "IESC", [685.0] * 6 + [342.5] * 6, [1_000_000] * 6 + [2_000_000] * 6)
    con.execute("UPDATE prices SET fetched_at = ?", [FETCHED_BEFORE_EX])
    actions.reconcile(con)
    assert _quarantine(con) == {"IESC": actions.QUARANTINE_SPLIT}

    con.execute("INSERT INTO corporate_actions VALUES ('IESC', ?, 'split', 2, "
                "'yfinance', now())", [SESSIONS[-6]])
    actions.reconcile(con)

    assert con.execute("SELECT outcome FROM split_adjustments WHERE ticker = 'IESC'"
                       ).fetchone()[0] == "applied"
    assert _quarantine(con) == {}


@pytest.mark.parametrize("source_result", ["proven", "mismatch", "missing", "exception", "no_post"])
def test_nightly_retries_no_bars_skip_only_with_complete_source_proof(
    con, monkeypatch, source_result,
):
    from engine import price_quarantine

    _nightly_clock(monkeypatch, [EX + timedelta(days=1)])
    db.init_schema(con)
    db.init_actions_schema(con)
    init_sim_schema(con)
    dates = SESSIONS[:EX_IDX] if source_result == "no_post" else SESSIONS
    insert_bars(con, TK, dates, close=[PRE if d < EX else POST for d in dates])
    con.execute("INSERT INTO universe (ticker,yf_ticker,active,liquid) VALUES (?, ?, TRUE, TRUE)",
                [TK, TK])
    con.execute("INSERT INTO corporate_actions VALUES (?, ?, 'split', ?, 'yfinance', now())",
                [TK, EX, RATIO])
    con.execute("INSERT INTO split_adjustments VALUES (?, ?, ?, 'skipped_no_bars', NULL, NULL, 0, now())",
                [TK, EX, RATIO])
    price_quarantine.set_quarantine(con, TK, reason=actions.QUARANTINE_SPLIT,
                                         evidence="recorded no-bars skip")
    before = {table: con.execute(f"SELECT * FROM {table}").fetchall()
              for table in ("prices", "split_adjustments", "price_quarantine", "audit_log")}
    calls = []

    def source(yf, ticker, start):
        calls.append((yf, ticker, start))
        if source_result == "exception":
            raise RuntimeError("source unavailable")
        if source_result == "missing":
            return {}
        history = dict.fromkeys(SESSIONS, POST)
        if source_result == "mismatch":
            history[SESSIONS[0]] = POST * 1.1
        return history

    monkeypatch.setattr(repair_integrity, "source_closes", source)
    summary = actions.reconcile(con)
    if source_result == "proven":
        assert summary["rows_restated"] == EX_IDX
        assert _verdict(con) == ("applied", EX, EX_IDX)
        assert list(_closes(con).values()) == pytest.approx([POST] * len(SESSIONS))
        assert _quarantine(con) == {}
        assert con.execute("SELECT COUNT(*) FROM price_observation_rejects "
                           "WHERE reason='split_restatement_predecessor'").fetchone() == (EX_IDX,)
        after = {table: con.execute(f"SELECT * FROM {table}").fetchall() for table in before}
        actions.reconcile(con)
        assert len(calls) == 1
        assert after == {table: con.execute(f"SELECT * FROM {table}").fetchall() for table in before}
    else:
        assert summary["rows_restated"] == 0
        assert before == {table: con.execute(f"SELECT * FROM {table}").fetchall() for table in before}
    assert len(calls) == (0 if source_result == "no_post" else 1)


@pytest.mark.parametrize("candidate_count", [8, 21])
def test_nightly_no_bars_source_retry_is_bounded(con, monkeypatch, candidate_count):
    db.init_schema(con)
    db.init_actions_schema(con)
    for k in range(candidate_count):
        ticker = f"NAME{k}"
        insert_bars(con, ticker, SESSIONS, close=_step(EX_IDX, PRE, POST))
        con.execute("INSERT INTO split_adjustments VALUES (?, ?, ?, 'skipped_no_bars', NULL, NULL, 0, now())",
                    [ticker, EX, RATIO])
    calls = []
    monkeypatch.setattr(repair_integrity, "source_closes",
                        lambda yf, ticker, start: calls.append(ticker) or {})
    nights = [EX + timedelta(days=1)]
    _nightly_clock(monkeypatch, nights)
    for _ in range((candidate_count + 2) // 3):
        before = len(calls)
        actions.reconcile(con)
        assert len(calls) - before <= 3
        nights[0] += timedelta(days=1)
        while nights[0].weekday() >= 5:
            nights[0] += timedelta(days=1)
    assert set(calls) == {f"NAME{k}" for k in range(candidate_count)}
    assert len(calls) == candidate_count
    assert con.execute("SELECT COUNT(*) FROM split_adjustments WHERE outcome='skipped_no_bars'"
                       ).fetchone() == (candidate_count,)


@pytest.mark.parametrize("refused_source", ["mismatch", "unavailable"])
@pytest.mark.parametrize("first_night_offset", [1, 2])
def test_no_bars_retry_rotates_past_permanent_refusals(
    con, monkeypatch, refused_source, first_night_offset,
):
    db.init_schema(con)
    db.init_actions_schema(con)
    init_sim_schema(con)
    refused = [f"OLD{k}" for k in range(5)]
    for ticker in (*refused, "NEW"):
        ex_idx = EX_IDX - 4 if ticker in refused else EX_IDX
        ex = SESSIONS[ex_idx]
        insert_bars(con, ticker, SESSIONS, close=_step(ex_idx, PRE, POST))
        con.execute("INSERT INTO split_adjustments VALUES (?, ?, ?, 'skipped_no_bars', NULL, NULL, 0, now())",
                    [ticker, ex, RATIO])
    nights = [EX + timedelta(days=first_night_offset)]
    _nightly_clock(monkeypatch, nights)
    calls = []

    def source(yf, ticker, start):
        calls.append(ticker)
        if ticker in refused and refused_source == "unavailable":
            return {}
        history = dict.fromkeys(SESSIONS, POST)
        if ticker in refused:
            history[SESSIONS[0]] *= 1.1
        return history

    monkeypatch.setattr(repair_integrity, "source_closes", source)
    for _ in range(2):
        before = len(calls)
        actions.reconcile(con)
        assert len(calls) - before <= 3
        if con.execute("SELECT outcome FROM split_adjustments WHERE ticker='NEW'"
                       ).fetchone() == ("applied",):
            break
        nights[0] += timedelta(days=1)
    assert "NEW" in calls
    assert con.execute("SELECT outcome, rows_restated FROM split_adjustments WHERE ticker='NEW'"
                       ).fetchone() == ("applied", EX_IDX)
    assert con.execute("SELECT COUNT(*) FROM split_adjustments WHERE ticker LIKE 'OLD%' "
                       "AND outcome='skipped_no_bars'").fetchone() == (5,)


def test_no_bars_retry_ages_out_without_fetch_or_row_logs(con, monkeypatch, caplog):
    db.init_schema(con)
    db.init_actions_schema(con)
    init_sim_schema(con)
    for ticker in ("AGED0", "AGED1"):
        insert_bars(con, ticker, SESSIONS, close=_step(EX_IDX, PRE, POST))
        con.execute("INSERT INTO split_adjustments VALUES (?, ?, ?, 'skipped_no_bars', NULL, NULL, 0, now())",
                    [ticker, EX, RATIO])
    before = con.execute("SELECT * FROM split_adjustments ORDER BY ticker").fetchall()

    _nightly_clock(monkeypatch, [EX + timedelta(days=61)])
    calls = []
    monkeypatch.setattr(repair_integrity, "source_closes",
                        lambda yf, ticker, start: calls.append(ticker) or {})
    result = actions.reconcile(con)
    assert calls == []
    assert result["no_bars_retry"]["aged_out"] == 2
    assert before == con.execute("SELECT * FROM split_adjustments ORDER BY ticker").fetchall()
    assert sum("aged_out=2" in record.message for record in caplog.records) == 1
    assert all("AGED0" not in record.message and "AGED1" not in record.message
               for record in caplog.records)


def _nightly_clock(monkeypatch, nights):
    class ClockMeta(type):
        def __instancecheck__(cls, instance):
            return isinstance(instance, datetime)

    class Clock(datetime, metaclass=ClockMeta):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(nights[0], time(12), tzinfo=tz)

    monkeypatch.setattr(actions, "datetime", Clock)


def test_no_bars_retry_refusal_logs_compact_evidence_summary(con, monkeypatch, caplog):
    """Refusing proof with thousands of dates in keep/pre_new_scale must never dump
    the full date list onto a single log line."""
    import logging
    from datetime import date

    _nightly_clock(monkeypatch, [EX + timedelta(days=1)])
    db.init_schema(con)
    db.init_actions_schema(con)
    init_sim_schema(con)
    insert_bars(con, TK, SESSIONS, close=_step(EX_IDX, PRE, POST))
    con.execute("INSERT INTO universe (ticker,yf_ticker,active,liquid) VALUES (?, ?, TRUE, TRUE)",
                [TK, TK])
    con.execute("INSERT INTO split_adjustments VALUES (?, ?, ?, 'skipped_no_bars', NULL, NULL, 0, now())",
                [TK, EX, RATIO])
    huge_dates = [date(2000, 1, 1) + timedelta(days=k) for k in range(6_600)]
    monkeypatch.setattr(repair_integrity, "source_closes", lambda *_a: {SESSIONS[0]: POST})
    monkeypatch.setattr(
        repair_integrity, "split_evidence",
        lambda *_a: {
            "proven": False,
            "break_date": EX.isoformat(),
            "break": EX,
            "keep": huge_dates,
            "pre_stored": 6_600,
            "pre_old_scale": 0,
            "pre_new_scale": [d.isoformat() for d in huge_dates],
            "pre_unproven": [d.isoformat() for d in huge_dates[:20]],
            "post_compared": 10,
            "post_off": [],
        },
    )
    with caplog.at_level(logging.INFO):
        actions.reconcile(con)
    refusal = [r.message for r in caplog.records if "proof refused" in r.message]
    assert len(refusal) == 1
    assert len(refusal[0]) < 1_000
    assert "'keep_count': 6600" in refusal[0]
    assert "'pre_new_scale_count': 6600" in refusal[0]
    assert huge_dates[10].isoformat() not in refusal[0]


def test_actions_sweep_and_reconcile_ignore_non_liquid_unbooked_penny_stocks(con):
    """Non-liquid names outside active books must be skipped by both the
    basis_unverified .actions sweep and unadjudicated split reconciliation."""
    db.init_schema(con)
    db.init_actions_schema(con)
    init_sim_schema(con)
    con.execute(
        "INSERT INTO portfolios (id, name, active, cash) VALUES ('live', 'live', TRUE, 1000)"
    )
    con.execute("INSERT INTO sim_positions VALUES ('live', 'HELD', 10, 5)")
    con.execute(
        "INSERT INTO sim_orders (id, portfolio_id, ticker, side, qty, signal_date, status) "
        "VALUES (1, 'live', 'PEND', 'buy', 10, ?, 'pending')", [SESSIONS[0]]
    )
    for tk, liq in (("LIQ", True), ("HELD", False), ("PEND", False), ("PENNY", False)):
        con.execute("INSERT INTO universe (ticker, yf_ticker, active, liquid) "
                    "VALUES (?, ?, TRUE, ?)", [tk, tk, liq])
        insert_bars(con, tk, SESSIONS[:5], close=10.0)
        db.append_price_observations(
            con,
            [{"ticker": tk, "date": SESSIONS[4], "open": 5., "high": 5.5,
              "low": 4.5, "close": 5., "volume": 1000}],
            reason="basis_unverified", batch_id=f"b-{tk}",
            recorded_at=datetime.now(timezone.utc),
        )
        # Split after the last bar we hold for PENNY (so without filter it would WARN skipped_no_bars).
        con.execute("INSERT INTO corporate_actions VALUES (?, ?, 'split', 0.1, 'yfinance', now())",
                    [tk, SESSIONS[4]])

    pairs, _src = actions._select_universe(
        con, {"top_n": 0, "rolling_slices": 0}, "incremental")
    selected = {tk for tk, _ in pairs}
    assert {"LIQ", "HELD", "PEND"} <= selected
    assert "PENNY" not in selected

    summary = actions.reconcile(con)
    assert summary["candidates"] == 3
    adjudicated = {r[0] for r in con.execute("SELECT ticker FROM split_adjustments").fetchall()}
    assert adjudicated == {"LIQ", "HELD", "PEND"}
    assert "PENNY" not in adjudicated


def test_scan_breaks_rejects_intraday_crash_without_opening_gap(con):
    """LITX/UVXY shape: opens flat (or up) relative to prev_close and crashes intraday
    to half price with a 2x volume spike — no opening-gap discontinuity -> not quarantined."""
    db.init_schema(con)
    db.init_actions_schema(con)
    con.execute("INSERT INTO universe (ticker, yf_ticker, active, liquid) VALUES "
                "('LITX', 'LITX', TRUE, TRUE), ('REAL', 'REAL', TRUE, TRUE)")
    days = SESSIONS[-12:]
    closes = [20.0] * 6 + [10.0] * 6
    # LITX opens UP on the crash day (21.0 vs prev close 20.0) then crashes intraday to 10.0.
    litx_opens = [20.0] * 6 + [21.0] + [10.0] * 5
    vols = [1_000_000] * 6 + [2_000_000] * 6
    insert_bars(con, "LITX", days, open_=litx_opens, close=closes,
                high=[max(o, c) for o, c in zip(litx_opens, closes, strict=True)],
                low=[min(o, c) for o, c in zip(litx_opens, closes, strict=True)],
                volume=vols)
    # REAL genuinely gaps down at open (10.2 vs prev close 20.0) -> still quarantined!
    real_opens = [20.0] * 6 + [10.2] + [10.0] * 5
    insert_bars(con, "REAL", days, open_=real_opens, close=closes,
                high=[max(o, c) for o, c in zip(real_opens, closes, strict=True)],
                low=[min(o, c) for o, c in zip(real_opens, closes, strict=True)],
                volume=vols)

    actions.scan_breaks(con)
    assert _quarantine(con) == {"REAL": actions.QUARANTINE_SPLIT}


def test_scan_breaks_uses_free_sources_sip_to_suppress_real_crashes_only(con, tmp_path):
    """SIP confirmation suppresses confirmed gap crashes (COGT/IREZ/NVDD) and single-bar
    V-rebounds (SOXL), while preserving quarantines for real splits (in free_splits),
    known skipped splits (in corporate_actions), and real Yahoo single-bar glitches (MNST)."""
    from engine import free_sources

    db.init_schema(con)
    db.init_actions_schema(con)
    days = SESSIONS[-12:]
    brk = days[6]
    prev = days[5]
    nxt = days[7]
    flat = [1_000_000] * 12
    split_vol = [1_000_000] * 6 + [2_000_000] * 6

    _liquid(con, "COGT", [40.0] * 6 + [20.0] * 6, split_vol)
    _liquid(con, "SOXL", [45.0] * 6 + [30.0] + [44.0] * 5, flat)
    _liquid(con, "FSPL", [100.0] * 6 + [50.0] * 6, split_vol)   # split recorded in free_splits
    _liquid(con, "EMBJ", [80.0] * 6 + [20.0] * 6, [1_000_000] * 6 + [4_000_000] * 6)
    _liquid(con, "MNST", [70.0] * 6 + [35.0] + [70.0] * 5, flat)  # Yahoo-only glitch

    # EMBJ has a skipped split in corporate_actions (must stay quarantined even if raw SIP matches).
    con.execute("INSERT INTO corporate_actions VALUES ('EMBJ', ?, 'split', 4.0, 'yfinance', now())",
                [brk])
    con.execute(
        "INSERT INTO split_adjustments VALUES "
        "('EMBJ', ?, 4.0, 'skipped_no_bars', NULL, NULL, 0, now())", [brk]
    )

    free_db = tmp_path / "free-sources.duckdb"
    fcon = duckdb.connect(str(free_db))
    free_sources.init_schema(fcon)
    ts = datetime(2024, 8, 1, 12, 0)
    fcon.executemany(
        "INSERT INTO free_daily_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'massive', ?, 'sha1')",
        [
            # COGT: exact SIP match on prev & brk, no split -> suppress
            (prev, "COGT", 40., 41., 39., 40., 1_000_000., 40., ts),
            (brk, "COGT", 20., 21., 19., 20., 2_000_000., 20., ts),
            # SOXL: exact SIP match on prev, brk & nxt, no split -> suppress
            (prev, "SOXL", 45., 46., 44., 45., 1_000_000., 45., ts),
            (brk, "SOXL", 30., 31., 29., 30., 1_000_000., 30., ts),
            (nxt, "SOXL", 44., 45., 43., 44., 1_000_000., 44., ts),
            # FSPL: raw SIP matches, but free_splits records a 2:1 split -> keep quarantined
            (prev, "FSPL", 100., 101., 99., 100., 1_000_000., 100., ts),
            (brk, "FSPL", 50., 51., 49., 50., 2_000_000., 50., ts),
            # EMBJ: raw SIP matches, no free_splits row, but skipped corporate_actions -> keep quarantined
            (prev, "EMBJ", 80., 81., 79., 80., 1_000_000., 80., ts),
            (brk, "EMBJ", 20., 21., 19., 20., 4_000_000., 20., ts),
            # MNST: SIP says close was 70 on brk (Yahoo's 35 was a real glitch!) -> keep quarantined
            (prev, "MNST", 70., 71., 69., 70., 1_000_000., 70., ts),
            (brk, "MNST", 70., 71., 69., 70., 1_000_000., 70., ts),
            (nxt, "MNST", 70., 71., 69., 70., 1_000_000., 70., ts),
        ],
    )
    fcon.execute(
        "INSERT INTO free_splits (ticker, ex_date, split_from, split_to, fetched_at, "
        "source_sha256, status) VALUES ('FSPL', ?, 1.0, 2.0, ?, 'sha1', 'active')",
        [brk, ts],
    )
    fcon.close()

    actions.scan_breaks(con, free_sources_db=free_db)
    assert _quarantine(con) == {
        "FSPL": actions.QUARANTINE_SPLIT,
        "EMBJ": actions.QUARANTINE_SPLIT,
        "MNST": actions.QUARANTINE_GLITCH,
    }
