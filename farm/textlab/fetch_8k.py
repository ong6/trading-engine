"""Text of original 8-K filings: the 8-K body and every EX-99, tags stripped, within 48,000 characters.

One request per filing streams EDGAR's complete submission file. Only the header and the wanted
documents are held (at most ``MAX_KEPT_BYTES``); reading stops at the first file EDGAR rendered
itself, which always follows the filer's documents. Each filing gets one record of what was used,
dropped or cut. A rerun skips recorded filings.

The limit is shared, not spent in order: ``fair_split`` keeps every document's beginning, short ones
whole. An event of several filings shares it among them first, so each filing's text is stored as a
list, one entry per document and each up to the limit; ``joined_text`` makes the model input from it.

Filings accepted after ``OPEN_THROUGH`` are refused unless the caller names a frozen registration
file and its hash, and that registration pins this parser version and the exact filing list.

    python -m farm.textlab.fetch_8k download --filings F.parquet --out DIR \\
        --registration R.json --registration-sha256 HASH [--limit N]
    python -m farm.textlab.fetch_8k measure ARCHIVE_DIR    # local complete submissions, no network
"""
from __future__ import annotations

import argparse
import collections
import glob
import hashlib
import json
import re
import time
from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime, timezone
from pathlib import Path

import requests

from engine import p16_filing_parser as parser
from engine import p16_filing_sources as sources
from engine import sec_acceptance
from engine.lib import jsonl
from engine.lib.provenance import canonical_sha256
from engine.lib.resources import advisory_file_lock, write_text_atomic
from sim import nyse

ET = sec_acceptance.ET
PARSER_VERSION = "fetch-8k-v2"
MAX_CHARS = 48_000
SEPARATOR = "\n\n"
MIN_BODY_CHARS = 200  # a shorter 8-K body is a cover image or a broken document
MIN_DOCUMENT_CHARS = 20
MAX_KEPT_BYTES = 32_000_000
MAX_STREAM_BYTES = 400_000_000
MAX_STREAM_SECONDS = 180
MAX_LINE_BYTES = 262_144
OPEN_THROUGH = date(2025, 8, 5)  # New York acceptance date
REQUEST_SPACING_SECONDS = 0.5
MAX_CONSECUTIVE_FAILURES = 5
RENDERED = ("XML", "EXCEL", "ZIP", "JSON", "RENDERED XBRL")
TAG = re.compile(rb"<(TYPE|SEQUENCE|FILENAME)>([^\r\n]*)")
INLINE_IMAGE = re.compile(rb"data:[\w/+.;-]+,[A-Za-z0-9+/=\s]{64,}")
ENDS_PARAGRAPH = {"p", "div", "table", "ul", "ol", "dl", "hr", "pre", "center", "h1", "h2", "h3", "h4", "h5", "h6"}
RAISED = "\x00"
RAISED_STYLE = re.compile(r"vertical-align:\s*super|(?<![\w-])top:\s*-", re.I)
INVISIBLE = re.compile("[\x00\u00ad\u200b-\u200d\u2060\ufeff]")
SYMBOL = re.compile(rb"<ix:nonNumeric[^>]*\"dei:TradingSymbol\"[^>]*>(.*?)</ix:nonNumeric>", re.I | re.S)


class FetchRefused(RuntimeError):
    """The requested filings may not be read, or the output belongs to another contract."""


class SubmissionStream:
    """Split one complete submission as its bytes arrive, holding only the wanted documents."""

    def __init__(self, max_kept: int = MAX_KEPT_BYTES):
        self.header, self.documents, self.read_bytes = bytearray(), [], 0
        self.complete = self.stopped_early = False
        self._room, self._tail, self._midline = max_kept, b"", False
        self._document, self._in_text = None, False

    @property
    def done(self) -> bool:
        return self.complete or self.stopped_early

    def feed(self, chunk: bytes) -> None:
        self.read_bytes += len(chunk)
        *lines, self._tail = (self._tail + chunk).split(b"\n")
        for line in lines:
            self._line(line + b"\n")
            if self.done:
                return
        if len(self._tail) > MAX_LINE_BYTES:
            self._line(self._tail)
            self._tail, self._midline = b"", True

    def close(self) -> None:
        if self._tail and not self.done:
            self._line(self._tail)

    def _line(self, line: bytes) -> None:
        starts, self._midline = not self._midline, False
        mark = line.strip().upper() if starts and len(line) < 40 else b""
        if mark == b"<DOCUMENT>":
            self._document, self._in_text = {"type": "", "sequence": None, "filename": ""}, False
        elif mark == b"</SEC-DOCUMENT>":
            self.complete = True
        elif self._document is None:
            if not self.documents:
                self.header += line
                if len(self.header) > parser.MAX_BYTES:
                    raise ValueError("submission header is too long")
        elif mark == b"</DOCUMENT>":
            self._document = None
        elif self._in_text:
            if mark == b"</TEXT>":
                self._in_text = False
            elif "raw" in self._document:
                kept = line[:self._room]
                self._room -= len(kept)
                self._document["raw"] += kept
                self._document["raw_cut"] |= len(kept) < len(line)
        elif mark == b"<TEXT>":
            self._in_text = True
            kind = self._document["type"]
            if kind.startswith(RENDERED):
                self.stopped_early = True
            elif kind == "8-K" or kind.startswith("EX-99"):
                self._document |= {"raw": bytearray(), "raw_cut": False}
                self.documents.append(self._document)
        elif found := TAG.match(line):
            value = found[2].decode("latin-1").strip()
            self._document[found[1].decode().lower()] = value.upper() if found[1] == b"TYPE" else value


class _Text(parser._VisibleText):
    """The shared reader with three repairs measured on the 2009-2024 archive.

    A new block ends an open paragraph, as in HTML; without that one unclosed hidden paragraph hides
    the rest of the document. A raised footnote mark is kept apart from the figure before it. Line
    breaks in HTML source are spaces. ``keep_hidden`` reads the text slide decks put behind images.
    """

    def __init__(self, *, plain: bool, keep_hidden: bool):
        super().__init__()
        self.plain, self.keep_hidden = plain, keep_hidden

    def handle_starttag(self, tag, attrs):
        if tag in ENDS_PARAGRAPH:
            for open_tag, _hidden in reversed(self.stack):
                if open_tag == "p":
                    self.handle_endtag("p")
                if open_tag in {"p", "table", "td", "th", "caption"}:
                    break
        if tag == "sup" or RAISED_STYLE.search(dict(attrs).get("style") or ""):
            self.parts.append(RAISED)
        if self.keep_hidden:
            attrs = [(name, value) for name, value in attrs if name not in {"style", "hidden"}]
        super().handle_starttag(tag, attrs)

    def handle_data(self, data):
        if not self.plain and not any(tag == "pre" for tag, _hidden in self.stack):
            data = re.sub(r"\s+", " ", data)
        super().handle_data(data)


def _read(body: str, *, plain: bool, keep_hidden: bool) -> str:
    reader = _Text(plain=plain, keep_hidden=keep_hidden)
    reader.feed(body)
    reader.close()
    joined = INVISIBLE.sub("", re.sub(rf"{RAISED}+(?=\d)", " ", "".join(reader.parts)))
    lines = ("\t".join(filter(None, (" ".join(cell.split()) for cell in line.split("\t"))))
             for line in joined.splitlines())
    return "\n".join(line for line in lines if line)


def _document_text(raw: bytes, filename: str) -> tuple[str, str]:
    """Text of one document, and ``used``, ``used_hidden`` or the reason it has none."""
    head = raw[:400].lstrip()
    if filename.lower().endswith(".pdf") or b"%PDF" in head or head.upper().startswith(b"<PDF>"):
        return "", "pdf"
    if re.match(rb"begin \d{3} ", head):
        return "", "binary"
    trimmed = INLINE_IMAGE.sub(b"", raw)
    try:
        body = trimmed.decode()
    except UnicodeDecodeError:  # older filing agents emit Windows-1252
        body = trimmed.decode("cp1252", errors="replace")
    for outcome in ("used", "used_hidden"):
        text = _read(body, plain=filename.lower().endswith(".txt"), keep_hidden=outcome == "used_hidden")
        if len(text) >= MIN_DOCUMENT_CHARS:
            return text, outcome
    return "", "image_only" if re.search(rb"<img\b", raw, re.I) else "no_text"


def fair_split(lengths: Sequence[int], limit: int) -> list[int]:
    """Characters to keep of each part so that all of them, joined by ``SEPARATOR``, fit the limit.

    Max-min fair: a part shorter than an equal share is kept whole and its unused room goes to the
    longer ones. Characters that do not divide equally go to the longest parts, later ones first.
    """
    lengths = [min(length, limit) for length in lengths]  # so a part stored up to the limit splits alike
    order = sorted((index for index, length in enumerate(lengths) if length), key=lambda index: lengths[index])
    room = limit - len(SEPARATOR) * max(0, len(order) - 1)
    if room < len(order):
        raise ValueError("more parts than the limit can hold")
    kept = [0] * len(lengths)
    for position, index in enumerate(order):
        kept[index] = min(lengths[index], room // (len(order) - position))
        room -= kept[index]
    return kept


def _joined_length(lengths: Iterable[int]) -> int:
    found = [length for length in lengths if length]
    return sum(found) + len(SEPARATOR) * max(0, len(found) - 1)


def joined_text(filings: Sequence[Sequence[str]]) -> tuple[str, list[list[int]]]:
    """The model input for one event, and the characters kept of each filing's documents.

    ``filings`` holds each filing's document texts, in acceptance order. The limit is shared among
    the filings by their whole length, then each filing's share among its documents.
    """
    lengths = [[len(part) for part in parts] for parts in filings]
    shares = fair_split([_joined_length(found) for found in lengths], MAX_CHARS)
    kept = [fair_split(found, share) for found, share in zip(lengths, shares, strict=True)]
    return SEPARATOR.join(part[:size] for parts, sizes in zip(filings, kept, strict=True)
                          for part, size in zip(parts, sizes, strict=True) if size), kept


def parse(stream: SubmissionStream, *, accession: str, cik: str | int | None = None) -> tuple[dict, list[str]]:
    """The record of one submission that was read as far as it is needed, and each document's text."""
    if not stream.done:
        raise ValueError("submission is truncated")
    header = bytes(stream.header)
    issuers = re.findall(rb"(?im)^\s*CENTRAL INDEX KEY:\s*([0-9]+)", header)
    clock = parser.submission_acceptance(  # checks the accession and that the issuer is a filer
        header + b"</SEC-DOCUMENT>", cik=cik or (issuers or [b"0"])[0].decode(), accession=accession)
    form = re.search(rb"(?im)^CONFORMED SUBMISSION TYPE:\s*(\S+)", header)
    parts, documents = [], []
    for item in stream.documents:
        raw = bytes(item["raw"])
        text, outcome = _document_text(raw, item["filename"])
        documents.append({key: item[key] for key in ("type", "sequence", "filename", "raw_cut")} | {
            "raw_bytes": len(raw), "raw_sha256": hashlib.sha256(raw).hexdigest(),
            "chars": len(text), "outcome": outcome})
        parts.append(text[:MAX_CHARS])
    text, (kept,) = joined_text([parts])
    for item, size in zip(documents, kept, strict=True):  # when the filing is an event of its own
        item["chars_kept"] = size
    found = _joined_length(item["chars"] for item in documents)
    bodies = [item for item in documents if item["type"] == "8-K"]
    symbols = {re.sub(rb"<[^>]*>", b"", symbol).decode("latin-1").strip().upper()
               for item in stream.documents if item["type"] == "8-K"
               for symbol in SYMBOL.findall(bytes(item["raw"]))}
    status = ("ok" if sum(item["chars"] for item in bodies) >= MIN_BODY_CHARS
              else "no_body" if not bodies else "body_unreadable")
    return {
        "accession": accession, "form": form[1].decode() if form else None, "status": status,
        "sgml_acceptance": clock, "parser_version": PARSER_VERSION, "documents": documents,
        "trading_symbols": sorted(symbols - {""}), "chars_total": found, "chars": len(text),
        "cut": found > MAX_CHARS, "parts_sha256": canonical_sha256(parts), "bytes_read": stream.read_bytes,
    }, parts


def needs_registration(filing: dict) -> bool:
    """True when any reading of the filing's clock, or its filing date, is after the open period."""
    label = filing.get("label")
    latest = sec_acceptance.label_available_at(label).astimezone(ET).date() if label else date.max
    return max(latest, date.fromisoformat(str(filing["filed"])[:10])) > OPEN_THROUGH


def check_registration(path: Path | None, sha256: str | None, filings_sha256: str) -> str:
    if path is None or not sha256:
        raise FetchRefused("filings accepted after the open period need a frozen registration and its hash")
    body = path.read_bytes()
    if hashlib.sha256(body).hexdigest() != sha256:
        raise FetchRefused("registration hash differs")
    found = json.loads(body)
    expected = {"status": "frozen", "parser_version": PARSER_VERSION, "filings_sha256": filings_sha256}
    if differing := [key for key, value in expected.items() if found.get(key) != value]:
        raise FetchRefused(f"registration does not freeze this run: {', '.join(differing)}")
    return sha256


def stream_response(url: str, user_agent: str, stream: SubmissionStream) -> sources.SecResponse:
    """Read one submission into ``stream``; the response carries the header, not the discarded body."""
    started, clock = datetime.now(timezone.utc), time.monotonic()
    try:
        with requests.get(
            url, headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"}, stream=True,
            timeout=(sources.CONNECT_TIMEOUT_SECONDS, sources.READ_TIMEOUT_SECONDS), allow_redirects=False,
        ) as raw:
            if raw.status_code == 200:
                for chunk in raw.iter_content(65_536):
                    stream.feed(chunk)
                    if stream.done:
                        break
                    if stream.read_bytes > MAX_STREAM_BYTES or time.monotonic() - clock > MAX_STREAM_SECONDS:
                        raise sources.SecUnavailable("stream_limit")
                stream.close()
    except (OSError, requests.RequestException) as exc:
        raise sources.SecUnavailable("request_failed") from exc
    return sources.SecResponse(
        raw.status_code, raw.headers.get("content-type", ""), dict(raw.headers), bytes(stream.header),
        started, datetime.now(timezone.utc), str(raw.url), stream.read_bytes, True)


def _validate(response: sources.SecResponse, request: sources.SecRequest) -> None:
    if response.final_url != request.url or 300 <= response.status_code < 400:
        raise sources.SecUnavailable("invalid_response")


def download(
    filings: list[dict], out: Path, *, filings_sha256: str = "", registration: Path | None = None,
    registration_sha256: str | None = None, limit: int | None = None,
    fetch: Callable = stream_response, sleep: Callable[[float], None] = time.sleep, environ=None,
    lock_path: Path = sources.DISPATCH_LOCK,
) -> dict:
    """Fetch, parse and record each filing once. Stops, resumable, when EDGAR pauses or keeps failing."""
    frozen = (check_registration(registration, registration_sha256, filings_sha256)
              if registration is not None or registration_sha256 or any(needs_registration(filing) for filing in filings) else None)
    records = out / "records.jsonl"
    out.mkdir(parents=True, exist_ok=True)
    counts, failures, last = collections.Counter(), 0, None
    with advisory_file_lock(out / ".fetch.lock", deadline=time.monotonic() + 1):
        done = set()
        for row in jsonl.read(records):
            if (row["parser_version"], row["registration_sha256"]) != (PARSER_VERSION, frozen):
                raise FetchRefused("the output folder belongs to another parser version or registration")
            done.add(row["accession"])
        pending = {filing["accession"]: filing for filing in filings if filing["accession"] not in done}
        for accession, filing in list(pending.items())[:limit]:
            if last is not None:
                sleep(max(0.0, REQUEST_SPACING_SECONDS - (time.monotonic() - last)))
            last, now, stream = time.monotonic(), datetime.now(timezone.utc), SubmissionStream()
            url = sources.archive_url(filing["cik"], accession, f"{accession}.txt")
            request = sources.SecRequest(accession, accession, "textlab-8k", "submission", url, 1, now, now)
            state = {"scan_id": accession, "scan_started_at": now, "scan_starts": 0, "next_session_at":
                     datetime.combine(nyse.next_session(now.astimezone(ET).date()), datetime.min.time(), ET)}
            try:
                response = sources.dispatch(
                    request, load_state=lambda state=state: state,
                    append_event=lambda event: jsonl.append(out / "requests.jsonl", event),
                    fetch=lambda url, agent, stream=stream: fetch(url, agent, stream),
                    lock_path=lock_path, environ=environ, sleep=sleep, validate=_validate)
                if response.status_code == 404:
                    record, parts = {"accession": accession, "status": "not_found",
                                     "parser_version": PARSER_VERSION}, []
                elif response.status_code != 200 or not stream.done:
                    raise sources.SecUnavailable(
                        "truncated" if response.status_code == 200 else f"http_{response.status_code}")
                else:
                    try:
                        record, parts = parse(stream, accession=accession, cik=filing["cik"])
                    except ValueError as exc:  # a whole submission that is not the one asked for
                        record, parts = {"accession": accession, "status": "unparseable", "reason": str(exc),
                                         "parser_version": PARSER_VERSION}, []
            except sources.SecUnavailable as exc:
                reason = exc.reason
                counts[f"failed: {reason}"] += 1
                failures += 1
                if failures >= MAX_CONSECUTIVE_FAILURES or reason in {
                        "unconfigured", "dispatcher_paused", "dispatcher_blocked", "http_403", "http_429"}:
                    return {"status": "stopped", "reason": reason, "counts": dict(counts)}
                continue
            failures = 0
            clock = record.get("sgml_acceptance")
            if frozen is None and clock and datetime.strptime(clock[:8], "%Y%m%d").date() > OPEN_THROUGH:
                raise FetchRefused(f"{accession} was accepted after the open period; its text was discarded")
            if any(parts):
                write_text_atomic(out / "text" / f"{accession}.json", json.dumps(parts, ensure_ascii=False))
            jsonl.append(records, {
                **record, "cik": int(filing["cik"]), "registration_sha256": frozen,
                "fetched_at": datetime.now(timezone.utc).isoformat()})
            counts[record["status"]] += 1
    return {"status": "incomplete" if any(key.startswith("failed:") for key in counts) else "completed",
            "counts": dict(counts)}


def parse_file(path: str | Path) -> tuple[dict, list[str]]:
    """Parse one complete submission already on disk through the same stream."""
    stream = SubmissionStream()
    with open(path, "rb") as handle:
        while not stream.done and (chunk := handle.read(65_536)):
            stream.feed(chunk)
    stream.close()
    found = re.search(rb"(?im)^ACCESSION NUMBER:\s*(\S+)", stream.header)
    return parse(stream, accession=found[1].decode() if found else "")


def measure(paths: Iterable[str]) -> dict:
    counts, documents = collections.Counter(), collections.Counter()
    for path in paths:
        try:
            record, _parts = parse_file(path)
        except ValueError as exc:
            counts[f"failed: {exc}"] += 1
            continue
        if record["form"] != "8-K":
            counts["other form"] += 1
            continue
        counts[record["status"]] += 1
        counts["cut"] += record["cut"]
        counts["a document lost to the cut"] += any(item["chars"] and not item["chars_kept"] for item in record["documents"])
        counts["cover symbol"] += bool(record["trading_symbols"])
        for item in record["documents"]:
            documents[f"{item['type'][:5]} {item['outcome']}"] += 1
    return {"filings": dict(counts), "documents": dict(documents)}


def main(argv: list[str] | None = None) -> None:
    root = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = root.add_subparsers(dest="command", required=True)
    get = commands.add_parser("download")
    get.add_argument("--filings", type=Path, required=True)
    get.add_argument("--out", type=Path, required=True)
    get.add_argument("--registration", type=Path, required=True)
    get.add_argument("--registration-sha256", required=True)
    get.add_argument("--limit", type=int)
    commands.add_parser("measure").add_argument("archive", type=Path)
    args = root.parse_args(argv)
    if args.command == "measure":
        print(json.dumps(measure(sorted(glob.glob(f"{args.archive}/*.raw"))), indent=1, sort_keys=True))
        return
    import duckdb

    eligible = duckdb.read_parquet(str(args.filings)).filter("eligible")
    filings = eligible.aggregate("accession, min(cik) AS cik, min(filed) AS filed, max(label) AS label").order(
        "filed, accession").fetchdf().to_dict("records")
    result = download(
        filings, args.out, filings_sha256=hashlib.sha256(args.filings.read_bytes()).hexdigest(),
        registration=args.registration, registration_sha256=args.registration_sha256, limit=args.limit)
    print(json.dumps(result))
    if result["status"] != "completed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
