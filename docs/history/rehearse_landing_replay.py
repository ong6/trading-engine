"""Dated release proof. Run with the pinned checkout on PYTHONPATH and a fresh output path.

Only four recorded sector boundary bars come from the supplied read-only generation.
The XS market, books and execution record are synthetic. Nothing here recovers a lost night.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

from engine import forward_review as sector
from engine import screen
from engine import xs_forward_review as xs
from engine.lib import db, snapshots
from sim import nyse, portfolio
from sim.schema import init_sim_schema, next_order_id
from sim.strategies.configs import config_by_id
from tests.conftest import PRICES_DDL, insert_bars
from tests.test_publish_snapshot import _repo
from tests.test_xs_forward_review import _freeze, _setup, _transition
from tools import backup_database, publish_snapshot


def attach(con, path, alias):
    escaped = str(path.resolve(strict=True)).replace("'", "''")
    con.execute(f"ATTACH '{escaped}' AS {alias} (READ_ONLY)")


def synthetic_primary(root, market):
    repo, template = _repo(root, cold=True)
    prior = xs.OBSERVATION_START
    primary = template.with_name("checkpoint.duckdb")
    sample = root / "xs-fixture.duckdb"
    with db.connect(sample) as con:
        con.execute(PRICES_DDL)
        init_sim_schema(con)
        _setup(con)
        boundary = _freeze(con)
        _transition(con)
        # Unlike the flat signal-history fixture, the new session has a traded range.
        insert_bars(con, "AAA", [prior], high=101, low=99)
    with db.connect(primary) as con:
        attach(con, template, "shape")
        con.execute("COPY FROM DATABASE shape TO checkpoint (SCHEMA)")
        for table in ("schema_migrations", "source_response_receipts"):
            con.execute(f"INSERT INTO {table} SELECT * FROM shape.{table}")
        con.execute("DETACH shape")
        attach(con, sample, "fixture")
        con.execute("INSERT INTO prices BY NAME SELECT * REPLACE "
                    "(date::TIMESTAMP + INTERVAL '22 hours' AS fetched_at, "
                    "date::TIMESTAMP + INTERVAL '22 hours' AS first_fetched_at) FROM fixture.prices")
        for table in ("universe", "universe_snapshot", "screen_results",
                      "portfolios", "sim_orders", "sim_fills", "sim_positions", "sim_equity"):
            con.execute(f"INSERT INTO {table} BY NAME SELECT * FROM fixture.{table}")
        con.execute("DETACH fixture")
        con.execute("INSERT INTO universe_snapshot SELECT ?,ticker,name,exchange,etf,member,"
                    "active,liquid FROM universe", [prior])
        tickers = sorted({p[0] for book in sector.EXPECTED_BASELINE_STATE.values()
                          for p in book["positions"]})
        with db.connect(market, read_only=True) as published:
            rows = published.execute(
                "SELECT ticker,date,open,high,low,close,volume,source,fetched_at,first_fetched_at "
                "FROM prices WHERE ticker IN ? AND date=? AND fetched_at<? ORDER BY ticker",
                [tickers, sector.OBSERVATION_START, prior + timedelta(days=1)]).fetchall()
        if [row[0] for row in rows] != tickers:
            raise ValueError("immutable sector boundary inputs unavailable; do not substitute bars")
        con.executemany("INSERT INTO prices (ticker,date,open,high,low,close,volume,source,"
                        "fetched_at,first_fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        for book, state in sector.EXPECTED_BASELINE_STATE.items():
            cfg = config_by_id(book)
            con.execute("INSERT INTO portfolios (id,name,strategy,config,created,active,cash,"
                        "initial_cash,execution_profile) VALUES (?,?,?,?,?,true,?,?,?)",
                        [book, cfg["name"], cfg["strategy"], json.dumps(cfg), sector.OBSERVATION_START,
                         state["cash"], sector.EXPECTED_INITIAL_CASH, sector.EXPECTED_EXECUTION_PROFILE])
            for ticker, qty, cost, _ in state["positions"]:
                con.execute("INSERT INTO sim_positions VALUES (?,?,?,?)", [book, ticker, qty, cost])
            for day in (sector.OBSERVATION_START, prior):
                portfolio.mark_to_market(con, book, day)
        con.execute("INSERT INTO portfolios (id,name,strategy,config,created,active,cash,initial_cash) "
                    "VALUES ('fixture','fixture','discretionary','{}',?,true,10000,10000)", [prior])
        portfolio.mark_to_market(con, "fixture", prior)
        con.execute("INSERT INTO sim_orders (id,portfolio_id,ticker,side,qty,signal_date,status) "
                    "VALUES (?,'fixture','AAA','buy',1,?,'pending')", [next_order_id(con), prior])
        for monitor, report in ((sector, sector.evaluate(con)), (xs, xs.evaluate(con, boundary))):
            assert report["observation"]["as_of"] == prior.isoformat()
            monitor.write_report(report, repo / "data")
        assert screen._run(con, repo / "data", prior.isoformat(), rerun=False, universe_policy="all") == 0
    return repo, primary


def records(book, data):
    tables = ("screen_results", "sim_equity", "sim_orders", "sim_fills", "sim_fill_costs",
              "sim_execution_attempts", "sim_positions", "sim_dividends", "split_adjustments")
    with db.connect(book, read_only=True) as con:
        rows = {t: con.execute(f"SELECT * FROM {t} ORDER BY ALL").fetchall() for t in tables}
    reports = [(data / "reports" / "forward" / f"{m.CANDIDATE_ID}.json").read_bytes()
               for m in (sector, xs)]
    return rows, reports


def rehearse(market: Path, root: Path):
    link = market.absolute()
    market = link.resolve(strict=True)
    if (link.name != "market-latest.duckdb" or not link.is_symlink()
            or market.parent != link.parent.resolve(strict=True) or market.parent.name != "snapshots"
            or market.parent.parent.name != "store"
            or not re.fullmatch(r"market-\d{8}T\d{12}Z\.duckdb", market.name)):
        raise ValueError("sector boundary quotes require the published latest generation")
    root = root.resolve()
    if (root.exists() or not root.parent.is_dir() or root.is_relative_to(sector.REPO_ROOT.resolve())
            or root.is_relative_to(market.parents[2])):
        raise ValueError("replay requires a fresh directory outside both checkouts")
    root.mkdir(mode=0o700)
    repo, primary = synthetic_primary(root, market)
    day = nyse.next_session(xs.OBSERVATION_START)
    capture = root / "session-inputs.duckdb"
    with db.connect(capture) as con:
        attach(con, primary, "prior")
        con.execute("CREATE TABLE prices AS SELECT * FROM prior.prices")
        for table in ("universe", "universe_snapshot", "price_quarantine", "corporate_actions",
                      "fundamentals", "earnings_calendar", "macro_signals", "split_adjustments",
                      "audit_log"):
            con.execute(f"CREATE TABLE {table} AS SELECT * FROM prior.{table}")
        con.execute("INSERT INTO prices BY NAME SELECT * REPLACE (? AS date, "
                    "?::TIMESTAMP + INTERVAL '22 hours' AS fetched_at, "
                    "?::TIMESTAMP + INTERVAL '22 hours' AS first_fetched_at) "
                    "FROM prior.prices WHERE ticker='AAA' AND date=?", [day, day, day, xs.OBSERVATION_START])
        con.execute("INSERT INTO universe_snapshot SELECT ?,ticker,name,exchange,etf,member,"
                    "active,liquid FROM universe", [day])
    with capture.open("rb") as stream:
        before_inputs = hashlib.file_digest(stream, "sha256").digest()
    manifest = publish_snapshot.publish_snapshot(repo, primary)
    destination = root / "restored"
    destination.mkdir()
    book = destination / "books.duckdb"
    with snapshots.pin_latest_generation(primary) as generation:
        assert backup_database._restore_generation(generation, book) == generation.source_snapshot
        backup_database._copy_generation_cohort(generation, destination)
    data = destination / "evidence" / "data"
    before, prior_reports = records(book, data)
    assert max(r[1] for r in before["sim_equity"]) == xs.OBSERVATION_START
    command = [sys.executable, "-m", "sim.league", "--db", str(book), "--data-dir", str(data),
               "--date", day.isoformat(), "--replay-inputs", str(capture)]
    subprocess.run(command, cwd=sector.REPO_ROOT, check=True)
    after, reports = records(book, data)
    assert len(after["sim_equity"]) == len(before["sim_equity"]) + 5
    fills = set(after["sim_fills"]) - set(before["sim_fills"])
    assert len(fills) == 1
    _, book_id, ticker, side, qty, filled_on, *_ = fills.pop()
    assert (book_id, ticker, side, qty, filled_on) == ("fixture", "AAA", "buy", 1, day)
    assert len(after["screen_results"]) > len(before["screen_results"])
    assert all(json.loads(report)["observation"]["as_of"] == day.isoformat() for report in reports)
    assert all(a != b for a, b in zip(prior_reports, reports, strict=True))
    subprocess.run(command, cwd=sector.REPO_ROOT, check=True)
    assert records(book, data) == (after, reports)
    with capture.open("rb") as stream:
        assert before_inputs == hashlib.file_digest(stream, "sha256").digest()
    print(f"PASS {manifest['generation_id']}: restored; advanced both monitors to {day}; "
          "5 equity marks; 1 next-open fill; repeat identical across 9 tables "
          "and both JSON reports; capture unchanged")


if __name__ == "__main__":
    if os.environ.get("PYTHONOPTIMIZE") or not __debug__:
        raise SystemExit("verification requires Python assertions enabled")
    if len(sys.argv) != 3:
        raise SystemExit("usage: rehearse_landing_replay.py PUBLISHED_SNAPSHOT NEW_OUTPUT")
    rehearse(Path(sys.argv[1]), Path(sys.argv[2]))
