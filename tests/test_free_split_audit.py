"""An independent split feed is a discovery source, never action authority."""
import hashlib
import json
import os
from datetime import datetime, timezone

import duckdb

from engine.free_split_audit import compare_history


def test_offline_split_comparison_separates_key_and_ratio_coverage(tmp_path):
    def page(stamp, rows):
        body = json.dumps({"status": "OK", "results": [
            {"ticker": ticker, "execution_date": f"2024-11-{day}", "split_from": 1, "split_to": to}
            for ticker, day, to in rows
        ]}).encode()
        path = tmp_path / (hashlib.sha256(body).hexdigest() + ".json")
        path.write_bytes(body)
        os.utime(path, (stamp.timestamp(), stamp.timestamp()))

    page(datetime(2024, 12, 2, tzinfo=timezone.utc),
         [("AAA", "04", 2), ("BBB", "05", 3), ("CCC", "06", 4)])
    page(datetime(2024, 12, 3, tzinfo=timezone.utc), [("AAA", "04", 2), ("CCC", "06", 5)])
    page(datetime(2024, 12, 5, tzinfo=timezone.utc), [("NEW", "05", 2)])
    with duckdb.connect() as con:
        con.execute("""CREATE TABLE corporate_actions AS SELECT ticker, d::DATE AS ex_date,
            2.0::DOUBLE AS value,'split' AS kind,'yfinance' AS source,NULL::TIMESTAMP AS fetched_at
            FROM (VALUES ('OLD','2024-01-01'),('AAA','2024-11-04'),('BBB','2024-11-05'),
                         ('NEW','2024-11-05'),('CCC','2024-11-06')) AS t(ticker,d)""")
        con.execute("UPDATE corporate_actions SET value=4 WHERE ticker='CCC'")
        con.execute("""CREATE TABLE split_adjustments(ticker VARCHAR, ex_date DATE,
            ratio DOUBLE, applied_at TIMESTAMP)""")
        result = compare_history(con, tmp_path, cutoff=datetime(2024, 12, 4, tzinfo=timezone.utc))
    rows = {row["ticker"]: row for row in result["rows"]}
    assert len(result["capture_pages"]) == 2
    assert {k: row["status"] for k, row in rows.items()} == {
        "OLD": "outside_feed_dates", "AAA": "exact", "BBB": "ratio_mismatch",
        "NEW": "missing_key", "CCC": "ratio_ambiguous",
    }
    assert rows["BBB"]["later_terminal_page_absences"] == 1
    assert rows["AAA"]["equal_page_mtime_by_yahoo_stamp"] is None
