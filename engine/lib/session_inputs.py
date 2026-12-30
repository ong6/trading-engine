"""Select the directory seen by the operational screen and league on a dated run."""
from datetime import date, datetime, timedelta, timezone

from engine.lib.util import table_exists
from sim import nyse


def use_session_directory(con, day: date, *, nightly_retry: bool = False) -> None:
    """On a historical run bind *all* universe reads to one complete observation.

    The temporary relation belongs to the entry point's private connection. This
    also covers strategy SQL and optional name-based exclusions, without changing
    the research engine's explicitly different historical membership policy.
    """
    # A later price cache can contain splits, corrected opens and dividends in
    # different share units. A directory observation alone can't date those.
    latest = con.execute("SELECT max(snapshot_date) FROM universe_snapshot").fetchone()[0]
    today = datetime.now(timezone.utc).date()
    delayed = today > nyse.next_session(day)
    # The normal nightly can finish the preceding session on a holiday after
    # its close was missing on the night. Preserve that producer's input cut.
    if nightly_retry and not delayed and day <= today and latest == today and not con.execute(
        "SELECT 1 FROM prices WHERE date>? LIMIT 1", [day]
    ).fetchone():
        return
    if not delayed and (latest is None or latest <= day) and today == day:
        return
    if con.execute("SELECT 1 FROM prices WHERE date>? LIMIT 1", [day]).fetchone():
        raise ValueError(f"price store is newer than {day}; use sim.league --replay-inputs")
    if not delayed and (latest is None or latest <= day):
        return
    for table, stamp in (("prices", "fetched_at"), ("corporate_actions", "fetched_at"),
                         ("split_adjustments", "applied_at"),
                         ("price_quarantine", "greatest(confirmed_at,resolved_at)")):
        if table_exists(con, table) and con.execute(
            f"SELECT 1 FROM {table} WHERE {stamp} >= ? LIMIT 1", [day + timedelta(days=1)]
        ).fetchone():
            raise ValueError(f"{table} is newer than {day}; use dated --replay-inputs")
    if delayed:
        from engine.market_date import validate_league_continuity

        validate_league_continuity(con, day)
    if not con.execute("SELECT 1 FROM universe_snapshot WHERE snapshot_date=? LIMIT 1",
                       [day]).fetchone():
        raise ValueError(f"missing session directory for {day}; refusing historical decisions")
    con.execute("CREATE TEMP TABLE universe AS SELECT ticker,name,exchange,etf,member,active,"
                "liquid FROM universe_snapshot WHERE snapshot_date=?", [day])
