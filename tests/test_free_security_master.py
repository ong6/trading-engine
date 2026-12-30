from datetime import date

import duckdb

from engine.free_security_master import classify_days


def test_dated_evidence_never_bridges_a_gap_or_imputes_one_issuer():
    with duckdb.connect() as con:
        con.execute("ATTACH ':memory:' AS market")
        con.execute("""CREATE TABLE market.prices AS SELECT 'OLD' AS ticker,d::DATE AS date
            FROM unnest(['2024-10-01','2024-10-02','2024-10-03','2024-10-04']) AS x(d)""")
        con.execute("""CREATE TABLE master_listings AS SELECT 'OLD' AS ticker,
            f::DATE AS valid_from,t::DATE AS valid_through,a::TIMESTAMPTZ AS available_at
            FROM (VALUES ('2024-09-01','2024-10-01','2024-12-01T12:00:00Z'),
                         ('2024-10-03','2024-10-03','2024-10-03T16:00:00Z')) AS x(f,t,a)""")
        con.execute("""CREATE TABLE master_identifiers AS SELECT 'OLD' AS ticker,
            d::DATE AS observed_on,c AS cik,'2024-10-05T15:00:00Z'::TIMESTAMPTZ AS available_at
            FROM (VALUES ('2024-10-03',1),('2024-10-03',2),('2024-10-04',2)) AS x(d,c)""")
        classify_days(con, source="prices", since=date(2024, 10, 1))
        assert con.execute("""SELECT listing_supported,listing_known_by_day_end,
            issuer_count,sole_observed_cik FROM master_day_evidence ORDER BY day""").fetchall() == [
            (True, False, 0, None), (False, False, 0, None),
            (True, True, 2, None), (False, False, 1, 2),
        ]
