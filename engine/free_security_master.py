"""Dated security evidence in an isolated scratch connection, not an execution master."""
from __future__ import annotations

from datetime import date


def classify_days(con, *, source: str, since: date) -> None:
    """Join staged listing/identifier observations to distinct snapshot symbol-days.

    Requires the read-only snapshot as ``market``, and caller-staged ``master_listings``
    and ``master_identifiers`` relations. Only temporary objects are produced.
    A CIK identifies a filer/issuer, never a security class. No forward filling.
    """
    if source == "membership":
        keys = "SELECT ticker,snapshot_date AS day FROM market.universe_snapshot WHERE active"
    elif source == "prices":
        keys = "SELECT ticker,date AS day FROM market.prices"
    else:
        raise ValueError("expected membership or prices")
    con.execute("CREATE OR REPLACE TEMP TABLE master_days AS "
                "SELECT DISTINCT ticker, day FROM (" + keys + ") k WHERE day>=?", [since])
    # Keep point observations on an equality join; never span gaps between two directories.
    con.execute("""CREATE OR REPLACE TEMP VIEW master_day_evidence AS
        WITH points AS (
            SELECT ticker,valid_from AS day,min(available_at) AS known,count(*) AS observations
            FROM master_listings WHERE valid_from=valid_through GROUP BY ALL
        ), intervals AS (
            SELECT k.ticker,k.day,min(l.available_at) AS known,count(*) AS intervals
            FROM master_days k JOIN master_listings l ON l.ticker=k.ticker
              AND l.valid_from<l.valid_through AND k.day BETWEEN l.valid_from AND l.valid_through
            GROUP BY ALL
        ), ids AS (
            SELECT ticker,observed_on AS day,count(DISTINCT cik) AS issuer_count,
                   min(cik) AS cik,min(available_at) AS first_receipt
            FROM master_identifiers WHERE ticker IS NOT NULL AND cik IS NOT NULL GROUP BY ALL
        )
        SELECT k.*,coalesce(p.observations,0)+coalesce(i.intervals,0)>0 AS listing_supported,
            coalesce(least(p.known,i.known) < ((k.day+1)::TIMESTAMP AT TIME ZONE 'America/New_York'),
                     false) AS listing_known_by_day_end,
            coalesce(ids.issuer_count,0) AS issuer_count,
            CASE WHEN ids.issuer_count=1 THEN ids.cik END AS sole_observed_cik,
            ids.first_receipt AS issuer_first_receipt
        FROM master_days k LEFT JOIN points p USING(ticker,day)
        LEFT JOIN intervals i USING(ticker,day) LEFT JOIN ids USING(ticker,day)""")
