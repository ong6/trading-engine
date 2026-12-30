"""Event table of original 8-Ks: acceptance, entry and exit sessions, eligibility and ticker.

Built from SEC's bulk submissions ZIP, Form 4 issuer symbols and daily bars. Every test uses only
what was known before the filing date: bars dated before it, and a ticker the issuer is shown to
have used by then. No price on or after a filing date is read, and no return is computed.

**Ticker.** First the issuer's tickers on the current SEC list that a Form 4 of the past year, the
filing's document name or its cover also shows (``current``). If none is shown, the latest earlier
Form 4 symbol (``form4``), unless another issuer has used it since. A listed ticker with no such
proof (``unproven``) is tried only when no Form 4 symbol is still trading, because it may have been
another company's at the time. The first candidate that passes the price tests is used.

**Clock.** The bulk file's acceptance label is UTC for nearly all recent filings, but not all. A
reading outside EDGAR's opening hours falls back to ``engine.sec_acceptance``'s later reading. The
table is provisional until ``--records`` (from ``fetch_8k``) supplies each filing's SGML clock and
the trading symbols on its own cover, which then decide the session and confirm the ticker.

    python -m farm.textlab.events --submissions submissions.zip --prices COPY.duckdb \\
        --accepted-after 2025-08-05 --last-entry 2026-09-18 --out DIR [--records records.jsonl]

``COPY.duckdb`` is a copy of the free-sources store: an open reader would block the live one's writer.
"""
from __future__ import annotations

import argparse
import bisect
import collections
import hashlib
import json
import multiprocessing
import re
import zipfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import duckdb
import pandas as pd

from engine import sec_acceptance
from engine.lib import db
from engine.lib.resources import write_text_atomic
from sim import nyse

ET = sec_acceptance.ET
EDGAR_OPEN, EDGAR_CLOSE = time(6), time(22, 5)
EXCHANGE = re.compile(r"\b(?:NYSE|NASDAQ|AMEX|OTC[A-Z]*)\b\s*[:/-]?")
SYMBOL = re.compile(r"[A-Z]{1,5}(?:[.-][A-Z])?")
NO_SYMBOL = {"NA", "NONE", ""}


@dataclass(frozen=True)
class Rule:
    entry_cutoff: time = time(9)
    hold_sessions: int = 5
    min_close: float = 5.0
    min_dollar_volume: float = 5_000_000.0
    bars: int = 60
    max_bar_age_days: int = 7
    symbol_lookback_days: int = 365


def accepted_at(label: str, sgml: str | None = None) -> tuple[datetime, str]:
    """New York acceptance time and the clock it came from."""
    if sgml:
        return sec_acceptance.sgml_acceptance(sgml).astimezone(ET), "sgml"
    wall = sec_acceptance.label_wall_clock(label)
    read = wall.replace(tzinfo=timezone.utc).astimezone(ET)
    if EDGAR_OPEN <= read.time() <= EDGAR_CLOSE:
        return read, "label_utc"
    return max(read, sec_acceptance.label_available_at(label).astimezone(ET)), "label_late"


def sessions_for(accepted: datetime, rule: Rule = Rule()) -> tuple[date, date]:
    """Entry session, and the exit session whose close ends the hold (entry is session one)."""
    if accepted.tzinfo is not None:
        accepted = accepted.astimezone(ET)
    day = accepted.date()
    entry = day if nyse.is_session(day) and accepted.time() <= rule.entry_cutoff else nyse.next_session(day)
    last = entry
    for _ in range(rule.hold_sessions - 1):
        last = nyse.next_session(last)
    return entry, last


def _key(ticker: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", ticker.upper())


def form4_symbols(raw: str) -> list[str]:
    """Tickers in a Form 4 symbol field, which filers type freely; anything unclear gives none."""
    if _key(raw) in NO_SYMBOL:
        return []
    text = EXCHANGE.sub("", raw.upper()).strip(" ()[]\"'")
    if re.fullmatch(r"[A-Z](?: [A-Z])+", text):
        return [text.replace(" ", "")]
    parts = [part.strip() for part in re.split(r"[,;/&]|\bAND\b", text)]
    if not all(map(SYMBOL.fullmatch, parts)) or len(parts) > 1 and min(map(len, parts)) == 1:
        return []  # "ANGPA/B" names a class, not the ticker B
    return [part.replace("-", ".") for part in parts]


_archive: zipfile.ZipFile  # one open handle per worker: listing a million members takes seconds


def _open(archive: str) -> None:
    global _archive
    _archive = zipfile.ZipFile(archive)


def _members(job: tuple[list[str], str, str]) -> tuple[list[tuple], list[tuple[int, dict]]]:
    names, first, last = job
    filings, issuers = [], []
    for name in names:
        body = _archive.read(name)
        if b'"8-K"' not in body:
            continue
        payload, cik = json.loads(body), int(name[3:13])
        rows = payload["filings"]["recent"] if "filings" in payload else payload
        for index, form in enumerate(rows["form"]):
            if form == "8-K" and first <= rows["filingDate"][index] <= last:
                filings.append((cik, *(rows[field][index] for field in (
                    "accessionNumber", "filingDate", "acceptanceDateTime", "items", "primaryDocument"))))
        if "filings" in payload:
            issuers.append((cik, _issuer(payload)))
    return filings, issuers


def _issuer(payload: dict) -> dict:
    return {"name": payload.get("name") or "", "sic": payload.get("sic") or "",
            "entity_type": payload.get("entityType") or "",
            "tickers": [ticker.upper().replace("-", ".") for ticker in payload.get("tickers") or []]}


def read_submissions(archive: Path, first: date, last: date, workers: int = 4) -> tuple[list[dict], dict]:
    """Original 8-Ks filed in the range, one row per issuer and accession, and their issuers."""
    with zipfile.ZipFile(archive) as source:
        names = sorted(name for name in source.namelist() if re.match(r"CIK\d{10}", name))
    jobs = [(names[start:start + 5_000], str(first), str(last)) for start in range(0, len(names), 5_000)]
    filings, issuers = {}, {}
    with ProcessPoolExecutor(min(workers, len(jobs)), multiprocessing.get_context("spawn"), _open, (str(archive),)) as pool:
        for found, companies in pool.map(_members, jobs):
            for cik, accession, filed, label, items, document in found:
                filings[cik, accession] = {
                    "cik": cik, "accession": accession, "filed": date.fromisoformat(filed), "label": label,
                    "items": items, "document": document}
            issuers |= dict(companies)
    with zipfile.ZipFile(archive) as source:  # issuers whose 8-Ks are all on an older page
        for cik in {cik for cik, _accession in filings} - set(issuers):
            issuers[cik] = _issuer(json.loads(source.read(f"CIK{cik:010d}.json")))
    return [filings[key] for key in sorted(filings)], issuers


def is_common_stock(issuer: dict) -> bool:
    """False for registered funds and for commodity, currency and coin trusts."""
    pooled = issuer["sic"] == "6221" or issuer["sic"] == "6199" and re.search(
        r"\b(ETF|FUND)\b", issuer["name"].upper())
    return issuer["entity_type"] == "operating" and not pooled


class Symbols:
    """Form 4 symbols by issuer and by symbol, read only up to the day before a filing."""

    def __init__(self, rows: list[tuple[int, date, str]]):
        self.by_issuer, self.by_symbol = collections.defaultdict(list), collections.defaultdict(list)
        for cik, day, raw in sorted(rows, key=lambda row: row[1]):
            if symbols := form4_symbols(raw):
                self.by_issuer[cik].append((day, symbols))
                for symbol in symbols:
                    self.by_symbol[symbol].append((day, cik))

    def before(self, cik: int, filed: date, lookback_days: int) -> list[tuple[date, list[str]]]:
        rows = self.by_issuer.get(cik, [])
        start, end = (bisect.bisect_left(rows, day, key=lambda row: row[0])
                      for day in (filed - timedelta(days=lookback_days), filed))
        return rows[start:end]

    def last_user(self, symbol: str, filed: date) -> set[int]:
        rows = self.by_symbol.get(symbol, [])
        rows = rows[:bisect.bisect_left(rows, filed, key=lambda row: row[0])]
        return {cik for day, cik in rows if day == rows[-1][0]}


def candidates(filing: dict, tickers: list[str], symbols: Symbols, rule: Rule = Rule(),
               cover: list[str] | None = None) -> list[tuple[str, str]]:
    """Ordered (ticker, basis) for one filing from what its filing date allows to be known."""
    prior = symbols.before(filing["cik"], filing["filed"], rule.symbol_lookback_days)
    shown = {_key(symbol) for _day, found in prior for symbol in found} | {_key(symbol) for symbol in cover or ()}
    if named := re.match(r"([a-z]+)[-_]?\d{8}", (filing["document"] or "").lower()):
        shown.add(_key(named[1]))
    if listed := [(ticker, "current") for ticker in tickers if _key(ticker) in shown]:
        return listed
    latest = {symbol: "form4" for day, found in prior if day == prior[-1][0] for symbol in found
              if filing["cik"] in symbols.last_user(symbol, filing["filed"])}
    return [*latest.items(), *((ticker, "unproven") for ticker in tickers)]


def measure(con: duckdb.DuckDBPyConnection, options: pd.DataFrame, rule: Rule) -> dict:
    """Last bar before each filing date, with the median dollar volume and bar count up to it."""
    with db.registered_frame(con, "options", options):
        rows = con.execute(f"""WITH bar AS MATERIALIZED (
                SELECT ticker, date, c, median(volume * c) OVER w AS dollar_volume, count(*) OVER w AS bars
                FROM free_daily_bars
                WHERE ticker IN (SELECT ticker FROM options) AND date < (SELECT max(filed) FROM options)
                WINDOW w AS (PARTITION BY ticker ORDER BY date
                             ROWS BETWEEN {rule.bars - 1} PRECEDING AND CURRENT ROW))
            SELECT o.ticker, o.filed, b.date, b.c, b.dollar_volume, b.bars
            FROM (SELECT DISTINCT ticker, CAST(filed AS DATE) AS filed FROM options) o
            ASOF JOIN bar b ON o.ticker = b.ticker AND o.filed > b.date""").fetchall()
    return {(ticker, filed): row for ticker, filed, *row in rows}


def _verdict(row: list | None, filed: date, rule: Rule) -> str:
    if row is None or (filed - row[0]).days > rule.max_bar_age_days:
        return "no_recent_bar"
    return ("few_bars" if row[3] < rule.bars else "low_price" if row[1] < rule.min_close
            else "low_dollar_volume" if row[2] < rule.min_dollar_volume else "")


def choose(options: list[tuple[str, str]], measured: dict, filed: date, rule: Rule,
           cover: list[str] | None = None) -> dict:
    """The first candidate that passes, or why none does. ``cover`` is the filing's own symbols."""
    if cover:
        keys = {_key(symbol) for symbol in cover}
        options = [(ticker, basis) for ticker, basis in options if _key(ticker) in keys]
        if not options:
            return {"eligible": False, "reason": "ticker_contradicted"}
    if not options:
        return {"eligible": False, "reason": "no_ticker"}
    judged = [(ticker, basis, _verdict(measured.get((ticker, filed)), filed, rule)) for ticker, basis in options]
    known = any(basis != "unproven" and verdict != "no_recent_bar" for _t, basis, verdict in judged)
    usable = [row for row in judged if row[1] != "unproven" or not known]
    ticker, basis, reason = next((row for row in usable if not row[2]), usable[0])
    day, close, dollar_volume, bars = measured.get((ticker, filed)) or (None,) * 4
    return {"eligible": not reason, "reason": reason, "ticker": ticker, "ticker_basis": basis,
            "bar_date": day, "prior_close": close, "dollar_volume": dollar_volume, "prior_bars": bars}


def build(filings: list[dict], issuers: dict, con: duckdb.DuckDBPyConnection, *, accepted_after: date,
          last_entry: date, records: dict[str, dict] | None = None, rule: Rule = Rule(),
          ) -> tuple[pd.DataFrame, pd.DataFrame]:
    """One row per issuer and filing in the window, and one row per ticker and entry session.

    ``con`` reads a store with the daily bar and Form 4 tables.
    """
    symbols = Symbols(con.execute("""SELECT DISTINCT issuer_cik, filing_date, trim(issuer_trading_symbol)
        FROM free_insider_submissions WHERE issuer_trading_symbol IS NOT NULL AND filing_date >= ?
        ORDER BY ALL""", [accepted_after - timedelta(days=rule.symbol_lookback_days)]).fetchall())
    rows, options = [], {}
    for filing in filings:
        record = (records or {}).get(filing["accession"], {})
        accepted, clock = accepted_at(filing["label"], record.get("sgml_acceptance"))
        entry, last = sessions_for(accepted, rule)
        if accepted.date() <= accepted_after or entry > last_entry:
            continue
        cutoff = min(filing["filed"], accepted.date())
        rows.append({**filing, "prior_to": cutoff, "accepted": accepted.replace(tzinfo=None), "clock": clock, "entry_session": entry,
                     "exit_session": last, "text_status": record.get("status")})
        options[filing["cik"], filing["accession"]] = (
            candidates(filing | {"filed": cutoff}, issuers[filing["cik"]]["tickers"], symbols, rule, record.get("trading_symbols")))
    flat = pd.DataFrame([(ticker, row["prior_to"]) for row in rows
                         for ticker, _basis in options[row["cik"], row["accession"]]],
                        columns=["ticker", "filed"]).drop_duplicates()
    measured = measure(con, flat, rule)
    blank = dict.fromkeys(("ticker", "ticker_basis", "bar_date", "prior_close", "dollar_volume", "prior_bars"))
    for row in rows:
        cover = (records or {}).get(row["accession"], {}).get("trading_symbols")
        found = choose(options[row["cik"], row["accession"]], measured, row["prior_to"], rule, cover)
        if not is_common_stock(issuers[row["cik"]]):
            found |= {"eligible": False, "reason": "not_common_stock"}
        elif found["eligible"] and row["text_status"] and found["ticker_basis"] == "unproven":
            found |= {"eligible": False, "reason": "ticker_unproven"}
        row |= blank | found
    table = pd.DataFrame(rows)
    chosen = table[table.eligible].sort_values(["ticker", "entry_session", "accepted", "accession"])
    chosen = chosen.drop_duplicates(["ticker", "entry_session", "accession"])
    events = chosen.groupby(["ticker", "entry_session"], as_index=False).agg(
        exit_session=("exit_session", "first"), accessions=("accession", list), filings=("accession", "size"),
        first_accepted=("accepted", "first"), last_accepted=("accepted", "last"),
        items=("items", lambda found: ",".join(sorted({item for row in found for item in row.split(",") if item}))))
    return table, events


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name, kind in (("submissions", Path), ("prices", Path), ("accepted-after", date.fromisoformat),
                       ("last-entry", date.fromisoformat), ("out", Path)):
        parser.add_argument(f"--{name}", type=kind, required=True)
    parser.add_argument("--records", type=Path)
    args = parser.parse_args(argv)
    filings, issuers = read_submissions(
        args.submissions, args.accepted_after - timedelta(days=5), args.last_entry + timedelta(days=5))
    records = None
    if args.records:
        records = {row["accession"]: row for row in map(json.loads, args.records.read_text().splitlines())}
    with db.connect(args.prices, read_only=True) as con:
        table, events = build(filings, issuers, con, accepted_after=args.accepted_after,
                              last_entry=args.last_entry, records=records)
        coverage = con.execute("SELECT count(*), min(date), max(date), max(fetched_at) "
                               "FROM free_daily_bars").fetchone()
        symbols_through = con.execute("SELECT max(filing_date) FROM free_insider_submissions").fetchone()[0]
        args.out.mkdir(parents=True, exist_ok=True)
        for name, frame in (("filings", table), ("events", events)):
            with db.registered_frame(con, "frame", frame):
                con.execute(f"COPY frame TO '{str(args.out / name).replace(chr(39), chr(39) * 2)}.parquet' (FORMAT parquet)")

    def digest(path: Path) -> str:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    receipt = {
        "accepted_after": args.accepted_after, "last_entry": args.last_entry, "rule": asdict(Rule()),
        "stage": "final" if records else "provisional", "submissions_sha256": digest(args.submissions),
        "records_sha256": digest(args.records) if args.records else None,
        "bars": dict(zip(("rows", "first", "last", "fetched_at"), coverage, strict=True)),
        "form4_symbols_through": symbols_through, "filings": len(table), "events": len(events),
        "issuers": int(table[table.eligible].cik.nunique()), "entry_sessions": int(events.entry_session.nunique()),
        "reasons": table.reason.replace("", "eligible").value_counts().to_dict(),
        "clocks": table.clock.value_counts().to_dict(),
        "ticker_basis": table[table.eligible].ticker_basis.value_counts().to_dict(),
        "filings_sha256": digest(args.out / "filings.parquet"), "events_sha256": digest(args.out / "events.parquet")}
    write_text_atomic(args.out / "receipt.json", json.dumps(receipt, indent=1, default=str) + "\n")
    print(json.dumps(receipt, indent=1, default=str))


if __name__ == "__main__":
    main()
