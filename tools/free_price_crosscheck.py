"""Write a retrospective bar-key census from immutable local files, without network access."""
from __future__ import annotations

import tempfile
from pathlib import Path

from engine import free_price_audit, verify_prices
from engine.lib import db


def _split_hints(con) -> None:
    # Only test a *basis hypothesis*: both sides can be wrong. Never alter a source value.
    con.execute("""CREATE TEMP TABLE possible_bases AS
        WITH clocks AS (
            SELECT k.ticker,k.date,
                   (p.fetched_at AT TIME ZONE 'UTC' AT TIME ZONE 'America/New_York')::DATE AS a,
                   (r.fetched_at AT TIME ZONE 'America/New_York')::DATE AS b
            FROM classified k JOIN prices p USING(ticker,date)
            JOIN provider_receipts r USING(date)
            WHERE classification='material_price' AND material_diff_mask=15
        )
        SELECT k.ticker,k.date, CASE WHEN k.a<k.b THEN product(s.value)
                    ELSE 1/product(s.value) END AS store_over_source
        FROM clocks k JOIN corporate_actions s ON s.kind='split' AND s.ticker=k.ticker
          AND s.ex_date>k.date AND s.ex_date>least(k.a,k.b) AND s.ex_date<=greatest(k.a,k.b)
        WHERE k.a IS NOT NULL AND s.value>0 AND isfinite(s.value) GROUP BY k.ticker,k.date,k.a,k.b
    """)
    conditions = []
    for stored, provider in (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c")):
        a, b = f"p.{stored}", f"s.{provider}*h.store_over_source"
        conditions.append(f"(abs({a}-{b}) < {verify_prices.TOLERANCE_ABS_USD} OR "
                          f"abs({a}-{b})/greatest(abs({a}),abs({b}))*10000 "
                          f"<= {verify_prices.TOLERANCE_BP})")
    con.execute("""CREATE TEMP TABLE basis_candidates AS
        SELECT h.ticker,h.date,h.store_over_source FROM possible_bases h
        JOIN prices p USING(ticker,date) JOIN provider_bars s USING(ticker,date)
        WHERE h.store_over_source<>1 AND isfinite(h.store_over_source) AND """
                + " AND ".join(conditions))


def write_crosscheck(snapshot: Path, archive_dir: Path, destination: Path) -> dict:
    """Write one diagnosis per stored ticker/day; refuse an existing output directory.

    ``snapshot`` must be an immutable published copy. Receipts later than its creation
    can be useful for this retrospective check, but never for a decision-time read.
    """
    snapshot = snapshot.resolve(strict=True)
    if snapshot == db.DEFAULT_DB.resolve() or snapshot.name == "market.duckdb":
        raise ValueError("use an immutable published snapshot, not the primary store")
    if destination.exists() or destination.is_symlink():
        raise ValueError("price census destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp, db.connect(
        snapshot, read_only=True, wait_s=0,
    ) as con:
        stage = Path(temp) / "census"
        stage.mkdir(mode=0o700)
        con.execute("SET threads=2")
        con.execute("SET memory_limit='3GB'")
        con.execute("SET temp_directory=?", [str(Path(temp) / "scratch")])
        con.execute("SET max_temp_directory_size='700MB'")
        def temp_view(name, path):
            literal = str(path).replace("'", "''")
            con.execute(f"CREATE TEMP VIEW {name} AS SELECT * FROM read_parquet('{literal}')")

        for key in ("bars", "receipts", "rejects"):
            temp_view(f"provider_{key}", archive_dir / f"{key}.parquet")
        as_of, expected = con.execute("SELECT max(date),count(*) FROM prices").fetchone()
        free_price_audit.classify_bars(con, as_of=as_of)
        # Parquet keeps the full key-level accounting cheap enough for a bounded scratch store.
        con.execute("COPY price_crosscheck TO ? (FORMAT PARQUET, COMPRESSION ZSTD)",
                    [str(stage / "keys.parquet")])
        temp_view("classified", stage / "keys.parquet")
        counts = dict(con.execute("SELECT classification,count(*) FROM classified GROUP BY 1").fetchall())
        if sum(counts.values()) != expected:
            raise ValueError("price census does not account for every stored key")
        _split_hints(con)
        con.execute("COPY basis_candidates TO ? (FORMAT PARQUET, COMPRESSION ZSTD)",
                    [str(stage / "basis.parquet")])
        candidates = con.execute("SELECT count(*) FROM basis_candidates").fetchone()[0]
        stage.rename(destination)
    return {"stored": expected, "as_of": str(as_of), "counts": counts,
            "split_scale_compatible": candidates}
