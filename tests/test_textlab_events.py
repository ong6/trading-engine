"""The 8-K event table: clocks, sessions, point-in-time tickers and eligibility."""
from __future__ import annotations

import json
import zipfile
from datetime import date, datetime, timedelta

import duckdb
import pytest

from farm.textlab import events
from sim import nyse

FILED = date(2026, 3, 11)  # a Wednesday
RULE = events.Rule()


@pytest.mark.parametrize("accepted, entry, last", [
    ("2024-03-11T12:59:00+00:00", "2024-03-11", "2024-03-15"),
    ("2026-03-11T09:00:00", "2026-03-11", "2026-03-17"),  # by 09:00 enters the same day, five closes in all
    ("2026-03-11T09:00:01", "2026-03-12", "2026-03-18"),
    ("2026-03-13T17:00:00", "2026-03-16", "2026-03-20"),
    ("2026-03-14T08:00:00", "2026-03-16", "2026-03-20"),  # Saturday
    ("2026-04-03T07:00:00", "2026-04-06", "2026-04-10"),  # Good Friday
])
def test_entry_and_exit_sessions(accepted, entry, last):
    found = events.sessions_for(datetime.fromisoformat(accepted))
    assert [str(day) for day in found] == [entry, last]


@pytest.mark.parametrize("label, sgml, wall, clock", [
    ("2026-03-11T12:30:00.000Z", None, "2026-03-11 08:30:00", "label_utc"),
    ("2026-01-12T12:30:00.000Z", None, "2026-01-12 07:30:00", "label_utc"),
    ("2026-03-11T08:45:00.000Z", None, "2026-03-11 08:45:00", "label_late"),  # 04:45 as UTC: EDGAR is shut
    ("2026-03-12T03:16:59.000Z", None, "2026-03-12 03:16:59", "label_late"),
    ("2026-03-11T12:30:00.000Z", "20260311091500", "2026-03-11 09:15:00", "sgml"),
])
def test_acceptance_clock(label, sgml, wall, clock):
    accepted, source = events.accepted_at(label, sgml)
    assert (str(accepted.replace(tzinfo=None)), source) == (wall, clock)


@pytest.mark.parametrize("raw, symbols", [
    ("ABC", ["ABC"]), ("NYSE: ABC", ["ABC"]), ("(abc)", ["ABC"]), ("A B C", ["ABC"]), ("ABC, ABC-B", ["ABC", "ABC.B"]),
    ("ABCA/ABCB", ["ABCA", "ABCB"]), ("ABCPA/B", []), ("N/A", []), ("N /A", []), ("none", []), ("[N/A]", []), ("-", []),
    ("1314152", []), ("NOT LISTED", []), ("Z AND ZG", []),
])
def test_form4_symbol_fields(raw, symbols):
    assert events.form4_symbols(raw) == symbols


def _names(filed, tickers, rows, document="d1d8k.htm", **options):
    filing = {"cik": 1, "filed": filed, "document": document}
    return events.candidates(filing, tickers, events.Symbols(rows), RULE, **options)


def test_a_listed_ticker_needs_proof_from_before_the_filing():
    before, same_day = FILED - timedelta(days=1), FILED
    assert _names(FILED, ["NEW"], [(1, before, "OLD")]) == [("OLD", "form4"), ("NEW", "unproven")]
    assert _names(FILED, ["NEW"], [(1, before, "OLD"), (1, same_day, "NEW")]) == [("OLD", "form4"), ("NEW", "unproven")]
    assert _names(same_day + timedelta(days=1), ["NEW"], [(1, before, "OLD"), (1, same_day, "NEW")]) == [("NEW", "current")]
    assert _names(FILED, ["NEW"], [(1, before, "OLD")], document="new-20260310.htm") == [("NEW", "current")]
    assert _names(FILED, ["ABCA", "ABCB"], [(1, before, "ABCB")]) == [("ABCB", "current")]
    assert _names(FILED, ["ABCA", "ABCB"], [(1, before, "ABCB")], cover=["ABCA", "ABCB"]) == [
        ("ABCA", "current"), ("ABCB", "current")]
    assert _names(FILED, [], [(1, FILED - timedelta(days=400), "OLD")]) == []


def test_a_symbol_another_issuer_has_used_since_is_not_inherited():
    old, newer = FILED - timedelta(days=90), FILED - timedelta(days=30)
    assert _names(FILED, [], [(1, old, "ABC"), (2, newer, "ABC")]) == []
    assert _names(FILED, [], [(1, newer, "ABC"), (2, old, "ABC")]) == [("ABC", "form4")]
    assert _names(FILED, [], [(1, old, "ABC"), (2, FILED, "ABC")]) == [("ABC", "form4")]


def _sessions(count, before=FILED):
    days, day = [], before - timedelta(days=1)
    while len(days) < count:
        if nyse.is_session(day):
            days.append(day)
        day -= timedelta(days=1)
    return days[::-1]


def _filing(cik, number, filed=FILED, label="2026-03-11T12:00:00.000Z", document="d1d8k.htm", items="8.01"):
    return {"cik": cik, "accession": f"0000000001-26-{number:06d}", "filed": filed, "label": label, "items": items,
            "document": document}


ISSUERS = {cik: {"name": f"Company {cik}", "sic": "3571", "entity_type": "operating", "tickers": tickers}
           for cik, tickers in {1: ["GOOD"], 2: ["THIN"], 3: ["LOWP"], 4: ["FEWB"], 5: ["GONE"], 6: ["FUND"], 7: [],
                                8: ["NEW"], 9: ["GOOD"]}.items()}
ISSUERS[6] |= {"sic": "6221", "name": "Metal Trust"}


@pytest.fixture
def prices(tmp_path):
    con = duckdb.connect(str(tmp_path / "prices.duckdb"))
    con.execute("CREATE TABLE free_daily_bars (ticker VARCHAR, date DATE, c DOUBLE, volume DOUBLE, fetched_at TIMESTAMP)")
    con.execute("CREATE TABLE free_insider_submissions (issuer_cik BIGINT, filing_date DATE, issuer_trading_symbol VARCHAR)")
    days = _sessions(61)
    for ticker, close, volume, dates in (
            ("GOOD", 5.0, 1_000_000, days), ("THIN", 5.0, 999_999, days), ("LOWP", 4.99, 9_000_000, days),
            ("FEWB", 50.0, 9_000_000, days[-59:]), ("GONE", 50.0, 9_000_000, _sessions(66)[:60]),
            ("FUND", 50.0, 9_000_000, days), ("OLD", 50.0, 9_000_000, days), ("NEW", 50.0, 9_000_000, days)):
        con.executemany("INSERT INTO free_daily_bars VALUES (?, ?, ?, ?, now()::TIMESTAMP)",
                        [(ticker, day, close, volume) for day in dates])
    con.executemany("INSERT INTO free_insider_submissions VALUES (?, ?, ?)", [
        *((cik, date(2026, 1, 5), ISSUERS[cik]["tickers"][0]) for cik in range(1, 7)), (8, date(2026, 1, 5), "OLD"),
        (9, date(2026, 1, 5), "GOOD")])
    yield con
    con.close()


def _build(con, filings, records=None):
    return events.build(filings, ISSUERS, con, accepted_after=date(2026, 3, 1), last_entry=date(2026, 3, 31), records=records)


def test_eligibility_names_the_first_failed_test(prices):
    table, found = _build(prices, [_filing(cik, cik) for cik in range(1, 9)])
    assert dict(zip(table.cik, table.reason, strict=True)) == {
        1: "", 2: "low_dollar_volume", 3: "low_price", 4: "few_bars", 5: "no_recent_bar", 6: "not_common_stock",
        7: "no_ticker", 8: ""}
    assert list(found.ticker) == ["GOOD", "OLD"]
    assert set(table.bar_date.dropna()) <= {day for day in _sessions(66)}


def test_nothing_dated_on_or_after_the_filing_changes_its_row(prices):
    filings = [_filing(cik, cik) for cik in range(1, 9)]
    before = _build(prices, filings)
    late = [FILED + timedelta(days=offset) for offset in range(6)]
    prices.executemany("INSERT INTO free_daily_bars VALUES (?, ?, 900.0, 1e9, now()::TIMESTAMP)",
                       [(ticker, day) for ticker in ("GOOD", "THIN", "LOWP", "FEWB", "GONE", "NEW", "OLD") for day in late])
    prices.executemany("INSERT INTO free_insider_submissions VALUES (?, ?, ?)",
                       [(cik, day, "NEW") for cik in range(1, 9) for day in late])
    for old, new in zip(before, _build(prices, filings), strict=True):
        assert old.equals(new)


def test_a_later_filing_date_cannot_admit_an_after_acceptance_bar(prices):
    later = FILED + timedelta(days=1)
    prices.execute("INSERT INTO free_daily_bars VALUES ('GOOD', ?, 1.0, 1e6, now())", [FILED])
    table, _ = _build(prices, [_filing(1, 1, filed=later)])
    assert table.iloc[0].eligible and table.iloc[0].bar_date < FILED


def test_filings_of_one_ticker_and_session_become_one_event(prices):
    evening, late = "2026-03-10T21:00:00.000Z", "2026-03-11T13:00:01.000Z"
    table, found = _build(prices, [
        _filing(1, 1, items="2.02,9.01"), _filing(1, 2, filed=FILED - timedelta(days=0), label=evening, items="8.01,9.01"),
        _filing(9, 1, items="2.02,9.01"), _filing(1, 3, label=late)])
    assert len(table) == 4 and list(found.filings) == [2, 1]
    first, second = found.itertuples()
    assert first.accessions == ["0000000001-26-000002", "0000000001-26-000001"]  # acceptance order, listed once
    assert (first.items, first.entry_session, first.exit_session) == ("2.02,8.01,9.01", FILED, date(2026, 3, 17))
    assert second.entry_session == date(2026, 3, 12)


def test_the_final_stage_uses_header_clocks_and_cover_symbols(prices):
    def record(number, clock="20260311080000", symbols=()):
        return {"accession": f"0000000001-26-{number:06d}", "status": "ok", "sgml_acceptance": clock,
                "trading_symbols": list(symbols)}

    prices.execute("DELETE FROM free_insider_submissions WHERE issuer_cik IN (8, 9)")
    filings = [_filing(1, 1), _filing(8, 8), _filing(9, 9)]
    provisional, _ = _build(prices, filings)
    assert list(provisional.ticker_basis) == ["current", "unproven", "unproven"]
    records = {row["accession"]: row for row in (
        record(1, "20260311093000", ["GOOD"]), record(8, symbols=["NEW"]), record(9))}
    final, _ = _build(prices, filings, records)
    assert list(final.reason) == ["", "", "ticker_unproven"]
    assert list(final.entry_session) == [date(2026, 3, 12), FILED, FILED] and set(final.clock) == {"sgml"}
    records["0000000001-26-000008"]["trading_symbols"] = ["OTHER"]
    assert list(_build(prices, filings, records)[0].reason) == ["", "ticker_contradicted", "ticker_unproven"]


def test_command_reads_the_bulk_archive_and_writes_a_receipt(prices, tmp_path, capsys):
    def page(rows):
        names = ("form", "accessionNumber", "filingDate", "acceptanceDateTime", "items", "primaryDocument")
        return {name: list(column) for name, column in zip(names, zip(*rows, strict=True), strict=True)}

    def row(form, number, filed="2026-03-11"):
        return form, f"0000000001-26-{number:06d}", filed, "2026-03-11T12:00:00.000Z", "8.01", "d1d8k.htm"

    company = {"name": "Company 1", "sic": "3571", "entityType": "operating", "tickers": ["GOOD"]}
    archive = tmp_path / "submissions.zip"
    with zipfile.ZipFile(archive, "w") as target:
        target.writestr("CIK0000000001.json", json.dumps(company | {"filings": {"recent": page([
            row("8-K", 1), row("8-K/A", 2), row("10-Q", 3), row("8-K", 4, "2020-01-02")])}}))
        target.writestr("CIK0000000002.json", json.dumps(company | {"filings": {"recent": page([row("4", 5)])}}))
        target.writestr("CIK0000000002-submissions-001.json", json.dumps(page([row("8-K", 6)])))
        target.writestr("placeholder.txt", "")
    prices.close()
    events.main(["--submissions", str(archive), "--prices", str(tmp_path / "prices.duckdb"), "--accepted-after",
                 "2026-03-01", "--last-entry", "2026-03-31", "--out", str(tmp_path / "out")])
    receipt = json.loads((tmp_path / "out" / "receipt.json").read_text())
    assert json.loads(capsys.readouterr().out) == receipt
    assert (receipt["stage"], receipt["filings"], receipt["reasons"]) == (
        "provisional", 2, {"eligible": 1, "low_dollar_volume": 1})  # its Form 4 symbol, THIN, still trades
    rows = duckdb.sql(f"SELECT accession, eligible FROM '{tmp_path}/out/filings.parquet' ORDER BY 1").fetchall()
    assert rows == [("0000000001-26-000001", True), ("0000000001-26-000006", False)]
