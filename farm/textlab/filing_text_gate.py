"""Retrospective filing-text gate for plan P27, step 6: can 8-K text be captured at all?

Reads v1's candidates from a published snapshot (read-only), fetches their 8-Ks through the shared
SEC dispatcher and reports how many yield usable text. No store writes, model calls, prices or
returns. Raw responses stay in ``--out``, which must be outside the repository.

    python -m farm.textlab.filing_text_gate --snapshot PATH --out DIR --window 0

The definitions below were fixed before the first run.

In scope   every 8-K and 8-K/A of a v1 candidate (mover or trend name), any item, accepted in the
           seven days up to that session's information cutoff, over ten completed sessions.
           ``--window 1`` is the ten sessions before those, without filings already in window 0.
Usable     the parser reports ``ready`` with every declared item except the exhibit list (9.01)
primary    located, and those sections hold at least 100 characters after their headings.
Captured   usable primary, and no EX-99 document left unparsed for want of a clear choice. With
           item 2.02 (results) an exhibit, when one is filed, must give at least 500 characters.
Gate       captured / in scope. A filing that cannot be fetched counts as not captured.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from engine import p16_filing_parser as parser
from engine import p16_filing_sources as sources
from engine.lib import db
from engine.lib.resources import write_text_atomic
from engine.lib.settings import REPO_ROOT

SESSIONS = 10
LOOKBACK = timedelta(days=7)
MIN_PRIMARY_CHARS = 100
MIN_EXHIBIT_CHARS = 500
MAX_REQUESTS = 1_200
SPACING_SECONDS = 0.5
SCAN_STARTS, SCAN_SECONDS = 200, 180
UNPARSED = {"ambiguous", "other_ex99_only"}


class Halt(RuntimeError):
    """SEC refused a request or the request budget is spent: stop, never retry."""


class Fetcher:
    """Cached, paced requests; every attempt is logged and counts against one budget."""

    def __init__(self, out: Path, *, dispatch=sources.dispatch, sleep=time.sleep,
                 clock=lambda: datetime.now(timezone.utc)):
        self.out, self.dispatch, self.sleep, self.clock = out, dispatch, sleep, clock
        self.log = out / "events.jsonl"
        self.events = ([json.loads(line) for line in self.log.read_text().splitlines()]
                       if self.log.exists() else [])
        self.scan_id, self.scan_started, self.last = "", None, None

    @property
    def requests(self) -> int:
        return sum(event["event_kind"] == "started" for event in self.events)

    def _append(self, event: dict) -> None:
        self.events.append(event)
        with self.log.open("a") as handle:
            handle.write(json.dumps(event, sort_keys=True) + "\n")

    def _scan(self) -> dict:
        now = self.clock()
        starts = sum(event["scan_id"] == self.scan_id and event["event_kind"] == "started"
                     for event in self.events)
        if (self.scan_started is None or starts >= SCAN_STARTS
                or (now - self.scan_started).total_seconds() >= SCAN_SECONDS):
            self.scan_id, self.scan_started, starts = f"p27-gate-{now.isoformat()}", now, 0
        return {"scan_id": self.scan_id, "scan_started_at": self.scan_started,
                "scan_starts": starts}

    def get(self, url: str, path: Path, kind: str) -> dict:
        """The saved body's receipt; at most one retry, only for a transport or server failure."""
        meta = path.with_name(path.name + ".json")
        if meta.exists():
            return json.loads(meta.read_text())
        path.parent.mkdir(parents=True, exist_ok=True)
        reason = ""
        for attempt in (1, 2):
            if self.requests >= MAX_REQUESTS:
                raise Halt("request budget spent")
            if self.last is not None:
                self.sleep(max(0.0, SPACING_SECONDS - (time.monotonic() - self.last)))
            state, self.last = self._scan(), time.monotonic()
            now = self.clock()
            request = sources.SecRequest(f"{path.name}-{attempt}", state["scan_id"], "p27-gate",
                                         kind, url, attempt, now, state["scan_started_at"])
            try:
                response = self.dispatch(request, load_state=lambda state=state: state,
                                         append_event=self._append,
                                         lock_path=self.out / "dispatch.lock")
            except sources.SecUnavailable as exc:
                reason = exc.reason
                if reason in {"request_failed", "invalid_response"}:
                    continue
                if reason != "response_oversized":
                    raise Halt(reason) from exc
                break
            if response.status_code in {403, 429}:
                raise Halt(f"http_{response.status_code}")
            if response.status_code == 200:
                partial = path.with_name(path.name + ".partial")
                with partial.open("wb") as handle:
                    handle.write(response.body)
                os.replace(partial, path)
                receipt = {"ok": True, "bytes": len(response.body),
                           "seconds": (response.received_at - response.requested_at).total_seconds(),
                           "received_at": response.received_at.isoformat()}
                write_text_atomic(meta, json.dumps(receipt))
                return receipt
            reason = f"http_{response.status_code}"
            if response.status_code < 500:
                break
        receipt = {"ok": False, "reason": reason}
        write_text_atomic(meta, json.dumps(receipt))
        return receipt


def candidates(snapshot: str) -> list[dict]:
    """Per session, newest first: the information cutoff and the candidate tickers."""
    con = db.connect(snapshot, read_only=True)
    try:
        rows = con.execute(
            "SELECT t.market_date,t.information_cutoff_at,LIST(DISTINCT d.ticker) "
            "FROM agent_evaluation_traces t JOIN agent_evaluation_decisions d ON d.trace_id=t.id "
            "WHERE t.policy_id='p15-scoring-v1' AND t.terminal_status='completed' "
            "AND json_extract_string(d.decision_payload,'$.stratum') IN ('mover','trend') "
            "GROUP BY 1,2 ORDER BY 1 DESC LIMIT ?", [2 * SESSIONS]).fetchall()
    finally:
        con.close()
    return [{"session": day.isoformat(), "cutoff": cutoff.replace(tzinfo=timezone.utc),
             "tickers": sorted(tickers)} for day, cutoff, tickers in rows]


def issuer_map(out: Path, fetcher: Fetcher) -> dict[str, str]:
    """Ticker to CIK from the SEC's own file; the store maps only names it once scanned."""
    path = out / "company_tickers.json"
    if not fetcher.get(sources.TICKER_MAP_URL, path, "ticker_map")["ok"]:
        raise Halt("ticker map unavailable")
    return {str(row["ticker"]).upper(): parser.cik_id(row["cik_str"])
            for row in json.loads(path.read_text()).values()}


def in_scope(sessions: list[dict], ciks: dict[str, str], filings: dict[str, list[dict]],
             ) -> dict[str, dict]:
    """Accession to filing for one window. The JSON clock is UTC; the SGML header rechecks it."""
    found = {}
    for session in sessions:
        for ticker in session["tickers"]:
            for filing in filings.get(ciks.get(ticker, ""), []):
                accepted = parser.timestamp(filing["json_acceptance"])
                if session["cutoff"] - LOOKBACK < accepted <= session["cutoff"]:
                    found[filing["accession"]] = {**filing, "cik": ciks[ticker]}
    return found


def assess(raw: bytes, filing: dict, received_at: str) -> dict:
    """Parse one submission and apply the definitions in the module docstring."""
    items = set(filing["metadata_items"])
    row = {"accession": filing["accession"], "form": filing["form"], "items": sorted(items),
           "results": "2.02" in items, "captured": False, "usable_primary": False,
           "usable_exhibit": False, "exhibit_reason": None, "reasons": []}
    try:
        record = parser.normalize_submission(
            raw, cik=filing["cik"], accession=filing["accession"], received_at=received_at,
            primary_filename=filing["primary_filename"], metadata_items=filing["metadata_items"],
            json_acceptance=filing["json_acceptance"], all_items=True)
    except (ValueError, LookupError) as exc:
        return {**row, "reasons": [f"refused: {exc}"]}
    primary_name = record["documents"][0]["filename"]
    primary = [span["text"] for span in record["spans"] if span["filename"] == primary_name]
    exhibit = sum(len(span["text"]) for span in record["spans"]
                  if span["filename"] != primary_name)
    body = sum(len(text.partition("\n")[2].strip()) for text in primary)
    reasons = []
    if record["missing_declared_items"]:
        reasons.append("declared item not located")
    elif record["status"] != "ready":
        reasons.append(record["status"])
    elif body < MIN_PRIMARY_CHARS:
        reasons.append("primary text too short")
    row["usable_primary"] = not reasons
    row["usable_exhibit"] = exhibit >= MIN_EXHIBIT_CHARS
    if record["exhibit_reason"] in UNPARSED:
        reasons.append(f"exhibit {record['exhibit_reason']}")
    elif row["results"] and record["exhibit_reason"] != "none_filed" and not row["usable_exhibit"]:
        reasons.append("results exhibit text too short")
    return {**row, "captured": not reasons, "reasons": reasons,
            "exhibit_reason": record["exhibit_reason"], "primary_chars": sum(map(len, primary)),
            "exhibit_chars": exhibit, "truncated": record["truncated"],
            "clock": record["acceptance"]["json_crosscheck"]}


def _spread(values: list[float]) -> dict | None:
    if not values:
        return None
    low, middle, high = np.percentile(values, [10, 50, 90])
    return {"p10": round(float(low), 2), "median": round(float(middle), 2),
            "p90": round(float(high), 2), "max": round(float(max(values)), 2)}


def _share(rows: list[dict], key: str) -> dict:
    hits = sum(bool(row[key]) for row in rows)
    return {"count": hits, "of": len(rows), "rate": round(hits / len(rows), 4) if rows else None}


def summarize(rows: list[dict]) -> dict:
    results = [row for row in rows if row["results"]]
    events = [row for row in rows if set(row["items"]) & parser.EVENTS.keys()]
    fetched = [row for row in rows if "bytes" in row]
    return {
        "captured": _share(rows, "captured"), "captured_event_items": _share(events, "captured"),
        "usable_primary": _share(rows, "usable_primary"),
        "results_with_exhibit": _share(results, "usable_exhibit"),
        "forms": dict(Counter(row["form"] for row in rows)),
        "exhibit_reasons": dict(Counter(str(row["exhibit_reason"]) for row in rows)),
        "failures": dict(Counter(reason for row in rows for reason in row["reasons"])),
        "acceptance_clock": dict(Counter(row["clock"] for row in rows if "clock" in row)),
        "truncated": sum(row.get("truncated", False) for row in rows),
        "primary_chars": _spread([row["primary_chars"] for row in rows if "primary_chars" in row]),
        "exhibit_chars": _spread([row["exhibit_chars"] for row in rows if row.get("exhibit_chars")]),
        "bytes": _spread([row["bytes"] for row in fetched]),
        "seconds": _spread([row["seconds"] for row in fetched]),
    }


def measure(snapshot: str, out: Path, window: int, fetcher: Fetcher) -> dict:
    sessions, ciks = candidates(snapshot), issuer_map(out, fetcher)
    windows = [sessions[:SESSIONS], sessions[SESSIONS:]]
    chosen = windows[window]
    tickers = {ticker for session in chosen for ticker in session["tickers"]}
    needed = sorted({ciks[ticker] for ticker in tickers if ticker in ciks})
    filings, failed = {}, {}
    for cik in needed:
        path = out / "submissions" / f"{cik}.json"
        receipt = fetcher.get(sources.submissions_url(cik), path, "submissions")
        try:
            if not receipt["ok"]:
                raise ValueError(receipt["reason"])
            payload = json.loads(path.read_text())
            filings[cik] = parser.parse_submissions(payload, expected_cik=cik)["filings"]
            recent = payload["filings"]["recent"]["filingDate"]
            older = payload["filings"].get("files")
            if older and min(recent) >= (chosen[-1]["cutoff"] - LOOKBACK).date().isoformat():
                raise ValueError("recent filings do not reach the window start")
        except ValueError as exc:
            failed[cik] = str(exc)
    scope = in_scope(chosen, ciks, filings)
    if window:
        for accession in in_scope(windows[0], ciks, filings):
            scope.pop(accession, None)
    rows = []
    for accession, filing in sorted(scope.items()):
        path = out / "filings" / f"{accession}.txt"
        receipt = fetcher.get(sources.archive_url(filing["cik"], accession, f"{accession}.txt"),
                              path, "submission")
        row = (assess(path.read_bytes(), filing, receipt["received_at"]) if receipt["ok"] else
               {**assess(b"", filing, "2026-01-01T00:00:00Z"),
                "reasons": [f"fetch: {receipt['reason']}"]})
        if receipt["ok"]:
            row.update(bytes=receipt["bytes"], seconds=receipt["seconds"])
        rows.append(row)
    write_text_atomic(out / f"rows-window{window}-{parser.PARSER_VERSION}.json",
                      json.dumps(rows, indent=1))
    return {"parser_version": parser.PARSER_VERSION, "window": window,
            "sessions": [chosen[-1]["session"], chosen[0]["session"], len(chosen)],
            "candidates": len(tickers), "without_cik": sorted(tickers - ciks.keys()),
            "issuers": len(needed), "issuer_list_failures": dict(Counter(failed.values())),
            "valid": not failed,  # an unread issuer list hides filings from the denominator
            "requests_used_in_total": fetcher.requests, **summarize(rows)}


def main(argv: list[str] | None = None) -> int:
    arguments = argparse.ArgumentParser(description=__doc__,
                                        formatter_class=argparse.RawDescriptionHelpFormatter)
    arguments.add_argument("--snapshot", required=True)
    arguments.add_argument("--out", type=Path, required=True)
    arguments.add_argument("--window", type=int, choices=(0, 1), default=0)
    args = arguments.parse_args(argv)
    out = args.out.resolve()
    if out.is_relative_to(REPO_ROOT.resolve()):
        arguments.error("--out must be outside the repository: raw filings are never committed")
    out.mkdir(parents=True, exist_ok=True)
    fetcher = Fetcher(out)
    try:
        result = measure(args.snapshot, out, args.window, fetcher)
    except Halt as exc:
        print(json.dumps({"status": "halted", "reason": str(exc),
                          "requests_used_in_total": fetcher.requests}))
        return 2
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
