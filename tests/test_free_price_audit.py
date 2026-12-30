from datetime import date

import duckdb
import pytest

from engine import free_price_audit, verify_prices

LATEST = date(2025, 8, 5)
D0, D1, GAP, D3 = (date(2025, 8, i) for i in (1, 2, 3, 4))
BAR = (10., 11., 9., 10., 100)


@pytest.fixture
def scratch():
    with duckdb.connect() as con:
        con.execute("""CREATE TABLE prices(ticker VARCHAR,date DATE,open DOUBLE,high DOUBLE,
            low DOUBLE,close DOUBLE,volume BIGINT,PRIMARY KEY(ticker,date))""")
        con.execute("""CREATE TABLE provider_bars(ticker VARCHAR,date DATE,o DOUBLE,h DOUBLE,
            l DOUBLE,c DOUBLE,volume DOUBLE)""")
        con.execute("CREATE TABLE provider_rejects(ticker VARCHAR,date DATE,reason VARCHAR)")
        con.execute("""CREATE TABLE provider_receipts(date DATE,fetched_at TIMESTAMPTZ,
            source_sha256 VARCHAR)""")
        for day in (D1, D3, LATEST):
            con.execute("INSERT INTO provider_receipts VALUES (?,now(),repeat('a',64))", [day])
        yield con


def _add(con, symbol, day, stored=BAR, provider=BAR):
    con.execute("INSERT INTO prices VALUES (?,?,?,?,?,?,?)", [symbol, day, *stored])
    if provider is not None:
        con.execute("INSERT INTO provider_bars VALUES (?,?,?,?,?,?,?)", [symbol, day, *provider])


def _result(con):
    free_price_audit.classify_bars(con, as_of=LATEST)
    rows = con.execute(
        "SELECT ticker,classification,exact_diff_mask,material_diff_mask FROM price_crosscheck"
    ).fetchall()
    assert len(rows) == con.execute("SELECT count(*) FROM prices").fetchone()[0]
    return {symbol: (category, exact_mask, material_mask) for symbol, category, exact_mask, material_mask in rows}


def test_coverage_rejects_and_duplicate_keys(scratch):
    for tk, day in (("OUT", D0), ("GAP", GAP), ("ABSENT", D1), ("REJECT", D3)):
        _add(scratch, tk, day, provider=None)
    _add(scratch, "DUP", D3)
    _add(scratch, "PARTIAL", D3)
    scratch.execute("INSERT INTO provider_bars SELECT * FROM provider_bars WHERE ticker='DUP'")
    scratch.execute("""INSERT INTO provider_rejects VALUES
        ('REJECT',?,'number'),('REJECT',?,'number'),('PARTIAL',?,'duplicate_ticker')""", [D3]*3)
    result = _result(scratch)
    for key, category in (("OUT", "outside_provider_window"), ("GAP", "no_provider_day"),
                          ("ABSENT", "missing_provider_ticker"), ("REJECT", "provider_rejected"),
                          ("DUP", "duplicate_provider_key"), ("PARTIAL", "duplicate_provider_key")):
        assert result[key] == (category, None, None)


def test_value_masks_and_provisional_open_classification(scratch):
    _add(scratch, "EXACT", D1)
    _add(scratch, "VOL", D1, provider=(*BAR[:4], 100.5))
    _add(scratch, "SMALL", D1, provider=(10., 11., 9., 10.005, 100))
    _add(scratch, "BOTH", D1, provider=(9.5, 11., 9., 10.5, 101))
    _add(scratch, "PROV", LATEST, stored=(12., 11., 9., 10., 100))
    _add(scratch, "CLOSE", LATEST, provider=(9.5, 11., 9., 10.5, 100))
    result = _result(scratch)
    assert result == {
        "EXACT": ("exact", 0, 0), "VOL": ("volume_only", 16, 0),
        "SMALL": ("within_tolerance", 8, 0), "BOTH": ("material_price", 25, 9),
        "PROV": ("provisional_ohl", 1, 1), "CLOSE": ("material_price", 9, 9),
    }
    assert verify_prices._within_tolerance(
        10, 10.005, verify_prices.TOLERANCE_BP, verify_prices.TOLERANCE_ABS_USD)


@pytest.mark.parametrize("bar,is_store", [
    ((None, 11., 9., 10., 100), True), ((12., 11., 9., 10., 100), True),
    ((10., 11., 9., float("nan"), 100), False), ((10., 11., 9., 10., None), False),
])
def test_invalid_values_are_not_agreement(scratch, bar, is_store):
    _add(scratch, "INVALID", D1, stored=bar if is_store else BAR, provider=BAR if is_store else bar)
    assert _result(scratch)["INVALID"] == (
        "invalid_store_bar" if is_store else "invalid_provider_bar", None, None)


def test_ambiguous_receipt_day_refuses_before_reporting(scratch):
    scratch.execute("INSERT INTO provider_receipts SELECT * FROM provider_receipts WHERE date=?", [D1])
    with pytest.raises(ValueError, match="receipt"):
        free_price_audit.classify_bars(scratch, as_of=LATEST)


def test_threshold_boundaries_and_integral_volume_precision(scratch):
    cases = [(10000., 9990.), (10000., 9989.), (1., 1.005), (1., 1.01)]
    for i, (a, b) in enumerate(cases):
        _add(scratch, str(i), D1, stored=(a, a, a, a, 100), provider=(b, b, b, b, 100))
    _add(scratch, "LARGE", D1, stored=(*BAR[:4], 2**53+1), provider=(*BAR[:4], float(2**53)))
    result = _result(scratch)
    for i, (a, b) in enumerate(cases):
        within = verify_prices._within_tolerance(
            a, b, verify_prices.TOLERANCE_BP, verify_prices.TOLERANCE_ABS_USD)
        assert result[str(i)] == ("within_tolerance" if within else "material_price",
                                  15, 0 if within else 15)
    assert result["LARGE"] == ("volume_only", 16, 0)
