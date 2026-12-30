"""Select the directory seen by the operational screen and league on a dated run."""
from datetime import date


def use_session_directory(con, day: date) -> None:
    """On a historical run bind *all* universe reads to one complete observation.

    The temporary relation belongs to the entry point's private connection. This
    also covers strategy SQL and optional name-based exclusions, without changing
    the research engine's explicitly different historical membership policy.
    """
    historical = con.execute(
        "SELECT EXISTS (FROM universe_snapshot WHERE snapshot_date > ?) "
        "OR EXISTS (FROM prices WHERE date > ?)", [day, day],
    ).fetchone()[0]
    if not historical:
        return
    if not con.execute("SELECT 1 FROM universe_snapshot WHERE snapshot_date=? LIMIT 1",
                       [day]).fetchone():
        raise ValueError(f"missing session directory for {day}; refusing historical decisions")
    con.execute("CREATE TEMP TABLE universe AS SELECT ticker,name,exchange,etf,member,active,"
                "liquid FROM universe_snapshot WHERE snapshot_date=?", [day])
