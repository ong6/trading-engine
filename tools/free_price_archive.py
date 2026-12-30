"""Offline staging of retained daily SIP receipts for a retrospective price audit."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from engine import free_sources, raw_payload
from engine.lib import db
from tools.free_sources import _parse_massive_cache_receipt

BAR_FIELDS = ("ticker", "date", "o", "h", "l", "c", "volume")


def _days(data_dir: Path):
    entries = []
    for path in (data_dir / "massive").iterdir():
        if path.name == "splits":
            continue
        day = date.fromisoformat(path.name)
        if day.isoformat() != path.name or path.is_symlink() or not path.is_dir():
            raise free_sources.FreeSourceError("invalid price archive day directory")
        entries.append((day, path))
    if not entries:
        raise free_sources.FreeSourceError("no dated price receipts")
    return sorted(entries)


def _read_day(day: date, directory: Path, observed_by: datetime):
    path = directory / "receipt.json"
    if path.is_symlink() or not path.is_file():
        raise free_sources.FreeSourceError("missing or unsafe price archive receipt")
    _, fetched, digest = _parse_massive_cache_receipt(path, day)
    if fetched > observed_by or fetched.astimezone(timezone.utc).date() < day:
        raise free_sources.FreeSourceError("price archive receipt outside observation window")
    body = raw_payload.read(directory / f"{digest}.json", expected_sha256=digest)
    accepted, rejected = free_sources.parse_massive_grouped_daily_with_rejects(body, day)
    issues = [(day, r["ticker"], r["reason"], r["row_index"]) for r in rejected]
    counts = Counter(r["ticker"] for r in accepted)
    counts.update(r["ticker"] for r in rejected if r["ticker"])
    # The source parser marks repeats only AFTER a valid row. A bad first row
    # followed by a good row is equally ambiguous for independent comparison.
    flagged = {r["ticker"] for r in rejected if r["reason"] == "duplicate_ticker"}
    issues.extend((day, t, "duplicate_ticker", None)
                  for t, count in counts.items() if count > 1 and t not in flagged)
    return accepted, issues, (day, fetched, digest, len(accepted), len(rejected))


def stage_archive(data_dir: Path, output: Path, *, observed_by: datetime) -> dict:
    """Publish a fresh private Parquet directory, or leave no result on failure.

    ``date`` is the requested session; ``fetched_at`` is the receipt instant.
    Files that did not exist at a market snapshot's cutoff can still support a
    retrospective cross-check, not a decision-time price. No requests or source DB.
    """
    if observed_by.utcoffset() is None:
        raise ValueError("price archive cutoff must be timezone-aware")
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    entries = _days(data_dir)
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with TemporaryDirectory(prefix=".price-stage-", dir=output.parent) as temp:
        staged = Path(temp) / "complete"
        staged.mkdir(mode=0o700)
        with db.connect(":memory:") as con:
            con.execute("SET threads=2")
            con.execute("SET memory_limit='1GB'")
            con.execute("SET temp_directory=''")
            con.execute("""CREATE TEMP TABLE bars(ticker VARCHAR,date DATE,o DOUBLE,h DOUBLE,
                l DOUBLE,c DOUBLE,volume DOUBLE)""")
            con.execute("""CREATE TEMP TABLE receipts(date DATE,fetched_at TIMESTAMPTZ,
                source_sha256 VARCHAR,accepted_rows BIGINT,rejected_rows BIGINT)""")
            con.execute("CREATE TEMP TABLE rejects(date DATE,ticker VARCHAR,reason VARCHAR,row_index INTEGER)")
            for day, path in entries:
                accepted, issues, receipt = _read_day(day, path, observed_by)
                if accepted:
                    frame = pd.DataFrame.from_records(accepted, columns=BAR_FIELDS)
                    with db.registered_frame(con, "incoming_bars", frame):
                        con.execute("INSERT INTO bars SELECT * FROM incoming_bars")
                if issues:
                    con.executemany("INSERT INTO rejects VALUES (?,?,?,?)", issues)
                con.execute("INSERT INTO receipts VALUES (?,?,?,?,?)", receipt)
            counts = {}
            for name in ("bars", "receipts", "rejects"):
                dest = staged / f"{name}.parquet"
                con.execute(f"COPY {name} TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [str(dest)])
                counts[name] = con.execute("SELECT count(*) FROM read_parquet(?)",
                                           [str(dest)]).fetchone()[0]
                if counts[name] != con.execute(f"SELECT count(*) FROM {name}").fetchone()[0]:
                    raise ValueError("price archive export count differs")
        if output.exists() or output.is_symlink():
            raise FileExistsError(output)
        staged.rename(output)
    return {**counts, "first_session": entries[0][0], "last_session": entries[-1][0]}
