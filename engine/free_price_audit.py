"""Account for every stored daily bar against a staged, independent capture.

This is a two-vintage diagnostic. Prices are compared as stored, with no
adjustment or alias guessing. A field disagreement is not a repair decision.
"""
from __future__ import annotations

from datetime import date

from engine.lib.data_quality import price_bar_sql
from engine.verify_prices import TOLERANCE_ABS_USD, TOLERANCE_BP

_FIELDS = ("o", "h", "l", "c")


def _mask(predicates: list[str]) -> str:
    return " + ".join(f"(CASE WHEN {expr} THEN {1 << i} ELSE 0 END)"
                      for i, expr in enumerate(predicates))


def classify_bars(con, *, as_of: date) -> None:
    """Build ``price_crosscheck`` (TEMP view) on a private scratch connection.

    Open the immutable snapshot read-only; its keyed ``prices`` table is the denominator. Stage validated
    ``provider_bars``, ``provider_receipts``, and ``provider_rejects`` first.
    ``as_of`` is the verifier's newest session. Outside/missing/rejected data
    is not agreement. Raw mismatch bits are O=1 H=2 L=4 C=8 V=16; material
    bits use the verifier's two OHLC thresholds, *including* measured OHL at
    the newest session. ``material_price`` and ``material_diff_mask`` here mean
    above *comparison* tolerance, not the verifier's separate ``MATERIAL_BP``
    summary threshold. The classification excludes newest-session OHL from
    alarms. Both masks are NULL when a valid pair could not be compared.
    """
    if type(as_of) is not date:
        raise ValueError("as_of must be a date")
    if con.execute("SELECT max(date)>? FROM prices", [as_of]).fetchone()[0]:
        raise ValueError("as_of precedes the end of the supplied snapshot")
    valid = con.execute("""SELECT count(*)>0 AND count(*)=count(DISTINCT date)
        AND count_if(fetched_at IS NULL OR source_sha256 IS NULL
            OR NOT regexp_full_match(source_sha256,'[0-9a-f]{64}'))=0
        FROM provider_receipts""").fetchone()[0]
    if not valid:
        raise ValueError("expected one identified provider receipt per staged day")

    con.execute("""CREATE OR REPLACE TEMP TABLE price_duplicate_keys AS
        SELECT ticker,date FROM provider_bars GROUP BY ALL HAVING count(*)>1""")
    store_valid = price_bar_sql("so", "sh", "sl", "sc", "sv")
    provisional_valid = price_bar_sql("sc", "sh", "sl", "sc", "sv")
    # Fractional volume is legitimate in the consolidated feed.
    provider_valid = price_bar_sql("po", "ph", "pl", "pc", "0")
    exact = _mask([f"s{k}<>p{k}" for k in _FIELDS] + [
        # Do not round a BIGINT to DOUBLE to compare large integral volumes.
        "pv<>trunc(pv) OR TRY_CAST(pv AS HUGEINT) IS DISTINCT FROM sv",
    ])
    material = _mask([
        f"abs(s{k}-p{k}) / greatest(abs(s{k}),abs(p{k})) * 10000 > {TOLERANCE_BP} "
        f"AND abs(s{k}-p{k}) >= {TOLERANCE_ABS_USD}" for k in _FIELDS
    ])
    con.execute(f"""CREATE OR REPLACE TEMP VIEW price_crosscheck AS
        WITH accepted AS (
            SELECT b.* FROM provider_bars b ANTI JOIN price_duplicate_keys USING (ticker,date)
        ), rejected AS (
            SELECT ticker,date,bool_or(reason='duplicate_ticker') AS duplicate
            FROM provider_rejects GROUP BY ALL
        ), joined AS (
            SELECT s.ticker,s.date,s.open AS so,s.high AS sh,s.low AS sl,s.close AS sc,s.volume AS sv,
                b.o AS po,b.h AS ph,b.l AS pl,b.c AS pc,b.volume AS pv,
                s.date=DATE '{as_of.isoformat()}' AS provisional,
                CASE WHEN s.date NOT BETWEEN first_date AND last_date THEN 'outside_provider_window'
                     WHEN r.date IS NULL THEN 'no_provider_day'
                     WHEN d.date IS NOT NULL OR j.duplicate THEN 'duplicate_provider_key'
                     WHEN j.date IS NOT NULL THEN 'provider_rejected'
                     WHEN b.date IS NULL THEN 'missing_provider_ticker' END AS missing
            FROM prices s
            CROSS JOIN (SELECT min(date) AS first_date,max(date) AS last_date FROM provider_receipts)
            LEFT JOIN provider_receipts r ON r.date=s.date
            LEFT JOIN accepted b ON (b.ticker,b.date)=(s.ticker,s.date)
            LEFT JOIN rejected j ON (j.ticker,j.date)=(s.ticker,s.date)
            LEFT JOIN price_duplicate_keys d ON (d.ticker,d.date)=(s.ticker,s.date)
        ), checked AS (
            SELECT *,CASE WHEN missing IS NOT NULL THEN missing
                WHEN NOT coalesce({store_valid} OR (provisional AND isfinite(so) AND so>0
                    AND {provisional_valid}),false) THEN 'invalid_store_bar'
                WHEN NOT coalesce({provider_valid} AND isfinite(pv) AND pv>=0,false)
                    THEN 'invalid_provider_bar' END AS unavailable
            FROM joined
        ), masked AS (
            SELECT ticker,date,provisional,unavailable,
                   CASE WHEN unavailable IS NULL THEN {exact} END AS exact_diff_mask,
                   CASE WHEN unavailable IS NULL THEN {material} END AS material_diff_mask
            FROM checked
        )
        SELECT ticker,date,
            CASE WHEN unavailable IS NOT NULL THEN unavailable
                 WHEN exact_diff_mask=0 THEN 'exact'
                 WHEN exact_diff_mask=16 THEN 'volume_only'
                 WHEN material_diff_mask=0 THEN 'within_tolerance'
                 WHEN provisional AND material_diff_mask<8 THEN 'provisional_ohl'
                 ELSE 'material_price' END AS classification,
            exact_diff_mask,material_diff_mask FROM masked""")
