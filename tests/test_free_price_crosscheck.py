import duckdb
import pytest

from engine.lib import db
from tools.free_price_crosscheck import _split_hints, write_crosscheck


def test_split_hint_needs_all_four_fields_and_intervening_action():
    with duckdb.connect() as con:
        con.execute("""CREATE TABLE prices AS SELECT s AS ticker,DATE '2024-10-01' AS date,
            20 AS open,22 AS high,18 AS low,20 AS close,'2024-10-02 22:00'::TIMESTAMP AS fetched_at
            FROM unnest(['A','B','C','D']) AS v(s)""")
        con.execute("""CREATE TABLE corporate_actions AS SELECT ticker,d::DATE AS ex_date,
            'split' AS kind,2::DOUBLE AS value FROM (VALUES
            ('A','2024-10-07'),('B','2024-10-07'),('C','2024-10-15')) AS s(ticker,d)""")
        con.execute("""CREATE TABLE provider_bars AS SELECT ticker,date,10 AS o,11 AS h,
            CASE WHEN ticker='B' THEN 8 ELSE 9 END AS l,10 AS c FROM prices""")
        con.execute("""CREATE TABLE provider_receipts AS SELECT DATE '2024-10-01' AS date,
            '2024-10-11T14:00:00Z'::TIMESTAMPTZ AS fetched_at""")
        con.execute("""CREATE TABLE classified AS SELECT ticker,date,'material_price' AS classification,
            15 AS material_diff_mask FROM prices""")
        _split_hints(con)
        assert con.execute("SELECT ticker,store_over_source FROM basis_candidates").fetchall() == [
            ("A", 2)
        ]


def test_crosscheck_exports_all_keys_and_refuses_occupied_destination(tmp_path):
    snapshot, result = tmp_path / "snapshot.duckdb", tmp_path / "result"
    with db.connect(snapshot) as con:
        con.execute("""CREATE TABLE prices AS SELECT 'A' AS ticker,d::DATE AS date,
            1.0 AS open,1.5 AS high,0.5 AS low,1.0 AS close,25 AS volume,
            '2024-11-02'::TIMESTAMP AS fetched_at FROM (VALUES ('2024-10-01'),('2024-11-01')) t(d)""")
        con.execute("CREATE TABLE corporate_actions(ticker VARCHAR,ex_date DATE, value DOUBLE,kind VARCHAR)")
        con.execute("""COPY (SELECT ticker,date,open AS o,high AS h,low AS l,close AS c,volume
            FROM prices WHERE date='2024-11-01') TO ? (FORMAT PARQUET)""", [str(tmp_path / "bars.parquet")])
        con.execute("""COPY (SELECT date,'2024-11-02T08:00:00Z'::TIMESTAMPTZ AS fetched_at,
            repeat('a',64) AS source_sha256 FROM prices WHERE date='2024-11-01')
            TO ? (FORMAT PARQUET)""", [str(tmp_path / "receipts.parquet")])
        con.execute("""COPY (SELECT date,ticker,'' AS reason FROM prices WHERE false)
            TO ? (FORMAT PARQUET)""", [str(tmp_path / "rejects.parquet")])
    report = write_crosscheck(snapshot, tmp_path, result)
    assert report["counts"] == {"outside_provider_window": 1, "exact": 1}
    assert report["stored"] == 2 and report["split_scale_compatible"] == 0
    with pytest.raises(ValueError, match="already exists"):
        write_crosscheck(snapshot, tmp_path, result)
