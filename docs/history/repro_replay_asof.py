"""One-off same-night compatibility proof, not a collector or a backtest.

Run this file with each checkout on PYTHONPATH, the same read-only snapshot,
and a different, empty output directory. Compare decisions.json as bytes.
"""
from __future__ import annotations

import json
import sys
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta, timezone
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from engine import screen
from engine.lib import db
from sim import league
from sim.schema import init_sim_schema


def compare_input(source, root):
    root.mkdir(parents=True, exist_ok=False)
    path = root / "working.duckdb"
    rows = {}
    sample = [r[0] for r in source.execute(
        "SELECT ticker FROM (SELECT ticker FROM universe WHERE active AND liquid "
        "ORDER BY ticker LIMIT 96) UNION SELECT DISTINCT ticker FROM sim_positions WHERE qty<>0 "
        "UNION SELECT 'SPY' ORDER BY ticker"
    ).fetchall()]
    with db.connect(path) as con:
        db.init_schema(con)
        db.init_actions_schema(con)
        db.init_mining_schema(con)
        db.init_signals_schema(con)
        init_sim_schema(con)
        # The same funded, empty books in both checkouts; never restore or
        # recompute a published forward record in this comparison.
        books = source.execute("SELECT id,name,strategy,config,created,active,initial_cash,"
                               "initial_cash AS cash,execution_profile FROM portfolios WHERE active"
                               ).fetch_df()
        with db.registered_frame(con, "_books", books):
            con.execute("INSERT INTO portfolios BY NAME SELECT * FROM _books")
    for day in map(date.fromisoformat, ("2026-12-21", "2026-12-22", "2026-12-23",
                                         "2026-12-24", "2026-12-28", "2026-12-29")):
        with db.connect(path) as con:
            for table, query, params in (
                ("universe", "SELECT ticker,name,exchange,etf,member,active,liquid "
                 "FROM universe_snapshot WHERE snapshot_date=? AND ticker IN (SELECT unnest(?))",
                 [day, sample]),
                ("prices", "SELECT * FROM prices WHERE ticker IN (SELECT unnest(?)) "
                 "AND date BETWEEN ? AND ?", [sample, day - timedelta(days=580), day]),
                ("corporate_actions", "SELECT * FROM corporate_actions WHERE ticker IN "
                 "(SELECT unnest(?)) AND ex_date<=?", [sample, day]),
                ("fundamentals", "SELECT * FROM fundamentals WHERE ticker IN (SELECT unnest(?)) "
                 "AND as_of<=?", [sample, day]),
                ("earnings_calendar", "SELECT * FROM earnings_calendar WHERE ticker IN "
                 "(SELECT unnest(?)) AND as_of<=?", [sample, day]),
                ("macro_signals", "SELECT * FROM macro_signals WHERE fetch_as_of<=?", [day]),
            ):
                frame = source.execute(query, params).fetch_df()
                if table in {"prices", "universe", "corporate_actions"}:
                    con.execute(f"DELETE FROM {table}")  # replace a private mutable input cache
                with db.registered_frame(con, "_input", frame):
                    con.execute(f"INSERT OR IGNORE INTO {table} BY NAME SELECT * FROM _input")
            con.execute("INSERT INTO universe_snapshot SELECT ?,ticker,name,exchange,etf,member,"
                        "active,liquid FROM universe", [day])
        # Exercise the normal same-day entry points, not the archive option.
        clock = (patch("engine.lib.session_inputs.datetime")
                 if find_spec("engine.lib.session_inputs") is not None else nullcontext())
        with clock as clock_type:
            if clock_type is not None:
                clock_type.now.return_value = datetime.combine(day, time(23), timezone.utc)
            if screen.run(str(path), root, day.isoformat(), False) or league.run(
                    str(path), root, day.isoformat(), False, False):
                raise RuntimeError(f"nightly refused {day}")
        with db.connect(path, read_only=True) as con:
            rows[str(day)] = {t: con.execute(f"SELECT * FROM {t} ORDER BY ALL").fetchall()
                              for t in ("screen_results", "sim_orders", "sim_fills",
                                        "sim_fill_costs", "sim_equity", "sim_execution_attempts",
                                        "sim_dividends", "sim_positions")}
    (root / "decisions.json").write_text(json.dumps(rows, default=str, allow_nan=False))


if __name__ == "__main__":
    with db.connect(Path(sys.argv[1]).resolve(strict=True), read_only=True) as conn:
        compare_input(conn, Path(sys.argv[2]))
