"""Pure W3 filing parsing; callers own HTTP, receipts, queues and persistence."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

from engine.lib.provenance import canonical_sha256

PARSER_VERSION = "p16-filings-parser-v2"
MAX_BYTES = 2_000_000  # an index page, or the selected documents of one submission
MAX_SUBMISSION_BYTES = 32_000_000  # a complete submission, images and XBRL included
EVENTS = {"2.02": "earnings", "2.01": "acquisition_disposition",
          "1.01": "material_agreement", "5.02": "management_change",
          "7.01": "regulation_fd", "8.01": "other_material"}
EXHIBIT_LIST_ITEM = "9.01"
ITEM_HEADING = re.compile(
    r"(?im)^\s*items?\s+(\d\.\d{2}(?:\s*(?:,|/|;|&|and)+\s*(?:items?\s+)?\d\.\d{2})*)\s*(?!\d)")
PRECEDENCE = ("2.02", "2.01", "1.01", "5.02", "7.01", "8.01")
BLOCKS = {"p", "div", "tr", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


def timestamp(value: str | datetime) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("timestamp requires an explicit offset")
    return parsed.astimezone(timezone.utc)


def acceptance_time(value: str) -> datetime:
    """SEC's unzoned SGML header is Eastern; never reinterpret ISO offsets."""
    if not re.fullmatch(r"[0-9]{14}", value):
        return timestamp(value)
    local = datetime.strptime(value, "%Y%m%d%H%M%S")
    zone = ZoneInfo("America/New_York")
    first, second = (local.replace(tzinfo=zone, fold=fold) for fold in (0, 1))
    if first.utcoffset() != second.utcoffset():
        raise ValueError("ambiguous or nonexistent SEC acceptance time")
    return first.astimezone(timezone.utc)


def resolve_acceptance(
    *,
    json_value: str | None = None,
    sgml_value: str | None = None,
    index_value: str | None = None,
    reference_received_at: str | datetime | None = None,
) -> dict:
    """Resolve an EDGAR acceptance from an SGML or bounded index reference.

    The submissions JSON clock is diagnostic because SEC bulk JSON has appeared
    with both UTC and Eastern wall-clock semantics behind a ``Z`` suffix.
    """
    references = []
    if sgml_value is not None:
        references.append(("sgml", acceptance_time(sgml_value)))
    if index_value is not None:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}", index_value):
            raise ValueError("invalid index acceptance")
        references.append(("index", acceptance_time(index_value.replace("-", "").replace(" ", "").replace(":", ""))))
    if not references:
        return {
            "status": "acceptance_pending_crosscheck",
            "accepted_at": None,
            "event_at": None,
            "published_at": None,
            "reference": None,
            "json_crosscheck": "unverified",
        }
    accepted_values = {accepted for _, accepted in references}
    if len(accepted_values) != 1:
        raise ValueError("acceptance reference conflict")
    accepted = accepted_values.pop()
    if reference_received_at is not None and accepted > timestamp(reference_received_at):
        raise ValueError("acceptance is later than reference receipt")
    crosscheck = "absent"
    if json_value is not None:
        try:
            literal = timestamp(json_value).replace(microsecond=0)
            if literal == accepted:
                crosscheck = "utc_matches"
            else:
                wall = datetime.fromisoformat(
                    json_value.replace("Z", "+00:00")
                ).replace(tzinfo=None)
                try:
                    eastern = acceptance_time(wall.strftime("%Y%m%d%H%M%S"))
                except ValueError:
                    eastern = None
                crosscheck = "eastern_clock_matches" if eastern == accepted else "mismatch"
        except (TypeError, ValueError, AttributeError):
            crosscheck = "invalid_json_timestamp"
    return {
        "status": "resolved",
        "accepted_at": accepted.isoformat(),
        "event_at": accepted.isoformat(),
        "published_at": accepted.isoformat(),
        "reference": "+".join(source for source, _ in references),
        "json_crosscheck": crosscheck,
    }


def index_acceptance(raw: bytes, *, accession: str) -> str:
    """Extract the sole Accepted field from a retained filing-index response."""
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_BYTES:
        raise ValueError("filing index must be complete bounded bytes")
    if not isinstance(accession, str) or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession):
        raise ValueError("invalid accession")
    text = visible_text(raw)
    if accession not in text:
        raise ValueError("filing index accession differs")
    values = re.findall(
        r"(?i)(?:^|\n)\s*Accepted\s*:?\s*"
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}\s+[0-9]{2}:[0-9]{2}:[0-9]{2})(?=\s|$)",
        text,
    )
    if len(values) != 1:
        raise ValueError("missing or ambiguous index acceptance")
    return " ".join(values[0].split())


def submission_acceptance(raw: bytes, *, cik: str | int, accession: str) -> str:
    """Extract acceptance from a complete SGML receipt after binding its identity.

    A combined filing lists every co-registrant, so the issuer must be one of them.
    """
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_SUBMISSION_BYTES:
        raise ValueError("submission must be complete bytes within the receipt limit")
    if not re.search(rb"(?im)^<SEC-DOCUMENT>", raw) or not re.search(rb"(?i)</SEC-DOCUMENT>\s*$", raw):
        raise ValueError("incomplete submission envelope")
    issuer = cik_id(cik)
    if not isinstance(accession, str) or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession):
        raise ValueError("invalid accession")
    header = re.split(rb"(?im)^<DOCUMENT>", raw, maxsplit=1)[0]
    numbers = [value.strip() for value in re.findall(
        rb"(?im)^\s*ACCESSION NUMBER:\s*([^\r\n]+)", header,
    )]
    issuers = re.findall(rb"(?im)^\s*CENTRAL INDEX KEY:\s*([0-9]+)", header)
    if numbers != [accession.encode()] or issuer not in {
            cik_id(value.decode()) for value in issuers}:
        raise ValueError("submission header identity differs")
    acceptances = re.findall(rb"(?im)^<ACCEPTANCE-DATETIME>([0-9]{14})\s*$", header)
    if len(acceptances) != 1:
        raise ValueError("missing or ambiguous acceptance header")
    return acceptances[0].decode()


def cik_id(value: str | int) -> str:
    if not re.fullmatch(r"[0-9]{1,10}", str(value)) or int(value) == 0:
        raise ValueError("invalid CIK")
    return str(int(value)).zfill(10)


def parse_submissions(payload: dict, *, expected_cik: str | int) -> dict:
    """Validate SEC parallel arrays without interpreting the JSON acceptance clock."""
    expected = cik_id(expected_cik)
    if not isinstance(payload, dict):
        raise ValueError("submissions payload is not an object")
    try:
        actual_cik = cik_id(payload.get("cik"))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid submissions CIK") from exc
    if actual_cik != expected:
        raise ValueError("submissions CIK differs")
    filings_payload = payload.get("filings")
    if not isinstance(filings_payload, dict):
        raise ValueError("submissions filings object is missing")
    recent = filings_payload.get("recent")
    required = {"accessionNumber", "acceptanceDateTime", "filingDate", "form",
                "items", "primaryDocument", "reportDate"}
    if not isinstance(recent, dict) or not required <= set(recent):
        raise ValueError("submissions recent arrays are missing")
    arrays = [recent[key] for key in required]
    if any(not isinstance(value, list) for value in arrays) or len({len(value) for value in arrays}) != 1:
        raise ValueError("submissions parallel arrays differ")
    filings, inventory = [], []
    for index, form in enumerate(recent["form"]):
        if not isinstance(form, str) or not form.strip():
            raise ValueError("invalid submissions form")
        accession = recent["accessionNumber"][index]
        if not isinstance(accession, str) or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession):
            raise ValueError("invalid submissions accession")
        if accession in inventory:
            raise ValueError("duplicate submissions accession")
        inventory.append(accession)
        filing_date = recent["filingDate"][index]
        report_date = recent["reportDate"][index]
        if not filing_date:
            raise ValueError("invalid submissions date")
        for value in (filing_date, report_date):
            if not value:
                continue
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except (TypeError, ValueError) as exc:
                raise ValueError("invalid submissions date") from exc
        raw_items = recent["items"][index]
        if not isinstance(raw_items, str):
            raise ValueError("invalid submissions item list")
        if form not in {"8-K", "8-K/A"}:
            continue  # other forms reuse this column for their own codes ("06b", "S-3")
        items = tuple(part.strip() for part in raw_items.split(",") if part.strip())
        # Before 2004-08 8-K items were single numbers.
        if any(not re.fullmatch(r"[0-9]\.\d{2}|1?[0-9]", item) for item in items):
            raise ValueError("invalid submissions item list")
        primary = recent["primaryDocument"][index]
        primary = safe_filename(primary) if primary else None
        raw_acceptance = recent["acceptanceDateTime"][index]
        if raw_acceptance is not None and not isinstance(raw_acceptance, str):
            raise ValueError("invalid submissions acceptance clock")
        filings.append({
            "accession": accession, "form": form, "filing_date": filing_date,
            "report_date": report_date or None, "json_acceptance": raw_acceptance,
            "primary_filename": primary,
            "metadata_items": items,
        })
    return {"cik": expected, "response_accessions": inventory, "filings": filings}


def filing_eligibility(
    candidate: dict,
    prior_facts: list[dict],
    *,
    activation_at,
    cik_entered_at,
    previous_accessions: set[str] | tuple[str, ...] = (),
    consumed_accessions: set[str] | tuple[str, ...] = (),
) -> str:
    """Apply pending-first R4 and the registered activation/universe-entry bound."""
    if candidate["accession"] in consumed_accessions:
        return "already_queued_or_consumed"
    if candidate["accession"] in previous_accessions:
        return "present_in_previous_response"
    if candidate.get("accepted_at") is None:
        return "acceptance_pending_crosscheck"
    accepted = timestamp(candidate["accepted_at"])
    if accepted > timestamp(candidate["available_at"]):
        return "invalid_future_acceptance"
    identity = ("entity_id", "fact_type", "event_at", "normalized_sha256")
    if any(all(prior.get(key) == candidate.get(key) for key in identity) for prior in prior_facts):
        return "duplicate"
    if accepted <= timestamp(activation_at):
        return "pre_activation"
    if accepted <= timestamp(cik_entered_at):
        return "pre_universe_entry"
    return "eligible"


def parse_reported_decimal(value) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    if not text or text.casefold() in {"nm", "n/m"} or text in {"—", "–", "-"}:
        return None
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
        if text.lstrip().startswith(("+", "-", "−")):
            return None
    text = text.replace(",", "").replace("−", "-")
    text = re.sub(r"^[\$€£¥]\s*", "", text)
    try:
        parsed = Decimal(text)
    except InvalidOperation:
        return None
    if not parsed.is_finite():
        return None
    return -parsed if negative else parsed


def eps_yoy_sign(rows: list[dict]) -> dict:
    """Return the sole comparable GAAP diluted-EPS pair using decimal arithmetic."""
    pairs: dict[tuple[Decimal, Decimal], set[str]] = {}
    for row in rows:
        if (str(row.get("measure", "")).casefold().replace(" ", "_") not in
                {"diluted_eps", "diluted_earnings_per_share"}
                or str(row.get("basis", "")).casefold() != "gaap"
                or row.get("comparison") != "year_over_year"
                or any(row.get(key) is not True for key in
                       ("same_currency", "same_duration", "same_scope", "same_split_basis"))):
            continue
        current = parse_reported_decimal(row.get("current"))
        prior = parse_reported_decimal(row.get("prior"))
        evidence_ids = row.get("evidence_ids", ())
        valid_evidence = (
            isinstance(evidence_ids, (list, tuple))
            and bool(evidence_ids)
            and all(
                isinstance(value, str) and bool(value.strip()) and value == value.strip()
                for value in evidence_ids
            )
        )
        if (current is None or prior is None or not valid_evidence
                or len(evidence_ids) != len(set(evidence_ids))):
            continue
        pairs.setdefault((current, prior), set()).update(evidence_ids)
    if len(pairs) != 1:
        return {"status": "unavailable", "current": None, "prior": None,
                "delta": None, "sign": None, "evidence_ids": []}
    (current, prior), evidence_ids = next(iter(pairs.items()))
    delta = current - prior
    return {"status": "available", "current": str(current), "prior": str(prior),
            "delta": str(delta), "sign": (delta > 0) - (delta < 0),
            "evidence_ids": sorted(evidence_ids)}


def eps_table_pairs(table: dict) -> list[dict]:
    """Convert a deterministically parsed EPS table into typed comparison rows."""
    if table.get("columns") != ["measure", "basis", "current", "prior"]:
        raise ValueError("unsupported EPS table headers")
    comparability = table.get("comparability")
    if not isinstance(comparability, dict):
        raise ValueError("missing EPS comparability")
    rows = table.get("rows", ())
    evidence_rows = table.get("row_evidence_ids")
    if not isinstance(rows, list) or not isinstance(evidence_rows, list) or len(evidence_rows) != len(rows):
        raise ValueError("missing EPS row evidence")
    pairs = []
    for cells, evidence_ids in zip(rows, evidence_rows, strict=True):
        if not isinstance(cells, list) or len(cells) != 4:
            raise ValueError("invalid EPS table row")
        if (not isinstance(evidence_ids, list) or len(evidence_ids) != 4
                or any(not isinstance(value, str) or not value.strip()
                       or value != value.strip() for value in evidence_ids)
                or len(evidence_ids) != len(set(evidence_ids))):
            raise ValueError("invalid EPS row evidence")
        measure, basis, current, prior = cells
        if measure != "Diluted EPS" or basis != "GAAP":
            continue
        pairs.append({
            **comparability,
            "measure": "diluted_eps",
            "basis": "GAAP",
            "current": current,
            "prior": prior,
            "evidence_ids": list(evidence_ids),
        })
    return pairs


def safe_filename(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}", value) or ".." in value:
        raise ValueError("unsafe SEC basename")
    return value


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.stack = [], []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        style = re.sub(r"\s+", "", attrs.get("style") or "").casefold()
        hidden = (tag in {"script", "style", "head", "ix:header", "ix:hidden", "template"}
                  or "display:none" in style or "visibility:hidden" in style or "hidden" in attrs)
        hidden = hidden or bool(self.stack and self.stack[-1][1])
        if not hidden:
            if tag in BLOCKS:
                inside_row = any(parent == "tr" for parent, _ in self.stack)
                self.parts.append(" " if inside_row and tag != "tr" else "\n")
            elif tag in {"td", "th"}:
                self.parts.append("\t")
        if tag not in VOID:
            self.stack.append((tag, hidden))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                if tag in BLOCKS and not self.stack[index][1]:
                    inside_row = any(parent == "tr" for parent, _ in self.stack[:index + 1])
                    self.parts.append(" " if inside_row and tag != "tr" else "\n")
                del self.stack[index:]
                break

    def handle_data(self, data):
        if not self.stack or not self.stack[-1][1]:
            inside_row = any(parent == "tr" for parent, _ in self.stack)
            self.parts.append(re.sub(r"\s+", " ", data) if inside_row else data)


def _safe_or_none(value: str) -> str | None:
    try:
        return safe_filename(value)
    except ValueError:
        return None


def _decoded(body: bytes, encoding: str) -> tuple[str, str]:
    """Visible text and the encoding used; older filing agents still emit Windows-1252."""
    try:
        return visible_text(body, encoding=encoding), encoding
    except UnicodeDecodeError:
        return visible_text(body.decode("cp1252", errors="replace").encode()), "cp1252"


def visible_text(body: bytes, *, encoding: str = "utf-8") -> str:
    parser = _VisibleText()
    parser.feed(body.decode(encoding))
    parser.close()
    lines = ["\t".join(" ".join(cell.split()) for cell in line.split("\t")).strip()
             for line in "".join(parser.parts).replace("\xa0", " ").splitlines()]
    return "\n".join(line for line in lines if line)


def _documents(raw: bytes) -> list[dict]:
    matches = list(re.finditer(rb"(?ims)^<DOCUMENT>[^\S\r\n]*\r?\n(.*?)^</DOCUMENT>[^\S\r\n]*\r?$", raw))
    if not matches or any(len(re.findall(pattern, raw)) != len(matches) for pattern in
                          (rb"(?im)^<DOCUMENT>", rb"(?im)^</DOCUMENT>")):
        raise ValueError("incomplete or nested document envelopes")
    documents = []
    for match in matches:
        block = match.group(1)
        text = re.search(rb"(?ims)^<TEXT>[^\S\r\n]*\r?\n(.*?)^</TEXT>[^\S\r\n]*\r?$", block)
        if text is None or len(re.findall(rb"(?im)^</?TEXT>", block)) != 2:
            raise ValueError("malformed document text envelope")
        header = block[:text.start()]
        fields = [re.findall(rb"(?im)^<" + name + rb">([^\r\n]+)", header)
                  for name in (b"TYPE", b"SEQUENCE", b"FILENAME")]
        if any(len(field) != 1 for field in fields):
            raise ValueError("missing or duplicate document metadata")
        kind, sequence, filename = [field[0].decode("ascii", errors="replace").strip()
                                    for field in fields]
        if not sequence.isascii() or not sequence.isdigit():
            raise ValueError("invalid document sequence")
        start, end = (match.start(1) + text.start(1), match.start(1) + text.end(1))
        descriptions = re.findall(rb"(?im)^<DESCRIPTION>([^\r\n]+)", header)
        if len(descriptions) > 1:
            raise ValueError("duplicate document description")
        description = descriptions[0].decode("utf-8", errors="replace").strip() if descriptions else ""
        documents.append({"type": kind.upper(), "sequence": int(sequence),
                          "filename": _safe_or_none(filename), "description": description,
                          "raw_start": start, "raw_end": end})
    names = [doc["filename"] for doc in documents if doc["filename"] is not None]
    if len(set(names)) != len(names):
        raise ValueError("duplicate document basename")
    return documents


def _select_exhibit(documents: list[dict], labels: dict[str, str]) -> tuple[list[dict], str, str]:
    """The results exhibit, its status, and why it was or was not selected."""
    candidates = [doc for doc in documents if doc["type"] not in {"8-K", "8-K/A"}]
    generic = [doc for doc in candidates if doc["type"] == "EX-99"]
    for reason, found in (
        ("typed", [doc for doc in candidates if re.fullmatch(r"EX-99\.0?1", doc["type"])]),
        ("index_label", [doc for doc in candidates if re.search(
            r"(?<![0-9])99\.1(?![0-9])", labels.get(doc["filename"], ""))]),
    ):
        if found:
            return (found, "ex99_1", reason) if len(found) == 1 else ([], "absent", "ambiguous")
    if len(generic) == 1:
        return generic, "ex99_sole", "sole_ex99"
    labelled = [doc for doc in generic if re.search(
        r"\bpress\s+release\b", f"{doc['description']} {labels.get(doc['filename'], '')}", re.I)]
    if len(labelled) == 1:
        return labelled, "ex99_sole", "labelled_ex99"
    if generic:
        return [], "absent", "ambiguous"
    others = any(doc["type"].startswith("EX-99") for doc in documents)
    return [], "absent", "other_ex99_only" if others else "none_filed"


def _excerpt(doc: dict, start: int, end: int, budget: int, source_hash: str) -> dict:
    if end - start > budget:
        cut = doc["text"].rfind("\n", start, start + budget + 1)
        end = cut if cut > start else start + budget
    lineage = {"source_sha256": source_hash, "filename": doc["filename"],
               "parser_version": PARSER_VERSION, "normalized_sha256": doc["normalized_sha256"],
               "start": start, "end": end}
    return {**lineage, "evidence_id": canonical_sha256(lineage), "text": doc["text"][start:end]}


def normalize_submission(
    raw: bytes, *, cik: str | int, accession: str, received_at: str | datetime,
    primary_filename: str | None = None, metadata_items: tuple[str, ...] | None = None,
    index_labels: dict[str, str] | None = None,
    json_acceptance: str | None = None,
    index_acceptance: str | None = None,
    encoding: str = "utf-8",
    all_items: bool = False,
) -> dict:
    """Normalize a complete SGML receipt without returning its private raw bytes.

    The size limit applies to the selected documents: images, XBRL and other exhibits are never
    decoded. An exhibit that is not parsed always has an ``exhibit_reason``. ``all_items`` keeps
    the text of every item except the exhibit list, not only those with an event kind.

    This is the complete-submission path, not an index/component downloader. Live
    availability covers this receipt only; a runner also gates map/index ingestion.
    """
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_SUBMISSION_BYTES:
        raise ValueError("submission must be complete bytes within the receipt limit")
    if not re.search(rb"(?im)^<SEC-DOCUMENT>", raw) or not re.search(rb"(?i)</SEC-DOCUMENT>\s*$", raw):
        raise ValueError("incomplete submission envelope")
    issuer = cik_id(cik)
    if not isinstance(accession, str) or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession):
        raise ValueError("invalid accession")
    sgml_acceptance = submission_acceptance(raw, cik=issuer, accession=accession)
    received = timestamp(received_at)
    acceptance = resolve_acceptance(
        json_value=json_acceptance,
        sgml_value=sgml_acceptance,
        index_value=index_acceptance,
        reference_received_at=received,
    )
    documents, source_hash = _documents(raw), hashlib.sha256(raw).hexdigest()
    primaries = [doc for doc in documents if doc["type"] in {"8-K", "8-K/A"}]
    if primary_filename is not None:
        primaries = [doc for doc in primaries if doc["filename"] == safe_filename(primary_filename)]
    if len(primaries) != 1:
        raise ValueError("missing or ambiguous primary document")
    exhibits, exhibit_status, exhibit_reason = _select_exhibit(documents, index_labels or {})
    primary, selected = primaries[0], [primaries[0], *exhibits]
    if any(doc["filename"] is None for doc in selected):
        raise ValueError("unsafe SEC basename")
    if sum(doc["raw_end"] - doc["raw_start"] for doc in selected) > MAX_BYTES:
        raise ValueError("selected documents exceed the parse limit")
    unsupported = False
    for doc in selected:
        body = raw[doc["raw_start"]:doc["raw_end"]]
        supported = doc["filename"].lower().endswith((".htm", ".html", ".txt")) and not body.lstrip().startswith(b"%PDF")
        unsupported |= not supported
        doc["text"], doc["encoding"] = _decoded(body, encoding) if supported else ("", None)
        doc["normalized_sha256"] = hashlib.sha256(doc["text"].encode()).hexdigest()
    headings = [(match, set(re.findall(r"\d\.\d{2}", match[1])))
                for match in ITEM_HEADING.finditer(primary["text"])]
    body_items = {item for _, found in headings for item in found}
    metadata_observed = metadata_items is not None
    declared = set(metadata_items or ())
    wanted = (body_items | declared) - {EXHIBIT_LIST_ITEM} if all_items else EVENTS.keys()
    items = sorted(body_items & wanted)
    missing_declared_items = sorted((declared & wanted) - body_items)
    spans, omitted, remaining = [], [], 8_000
    for index, (match, found) in enumerate(headings):
        if not found & wanted:
            continue
        end = headings[index + 1][0].start() if index + 1 < len(headings) else len(primary["text"])
        span = _excerpt(primary, match.start(), end, remaining, source_hash)
        if span["end"] < end:
            omitted.append({"filename": primary["filename"], "start": span["end"], "end": end})
        if span["text"]:
            spans.append(span)
            remaining -= len(span["text"])
    primary_readable = bool(spans)
    if exhibits:
        span = _excerpt(exhibits[0], 0, len(exhibits[0]["text"]), 32_000, source_hash)
        if span["end"] < len(exhibits[0]["text"]):
            omitted.append({"filename": exhibits[0]["filename"], "start": span["end"], "end": len(exhibits[0]["text"])})
        if span["text"]:
            spans.append(span)
    status = "ready" if items and primary_readable and not missing_declared_items else "extraction_unavailable"
    if unsupported or exhibits and not exhibits[0]["text"]:
        status = "unsupported_format" if unsupported else "extraction_unavailable"
    identity = {"cik": issuer, "accession": accession, "accepted_at": acceptance["accepted_at"],
                "parser_version": PARSER_VERSION, "items": items,
                "documents": [{key: doc[key] for key in ("type", "filename", "normalized_sha256")}
                              for doc in selected]}
    selection_reasons = {
        primary["filename"]: "primary",
        **({exhibits[0]["filename"]: exhibit_status} if exhibits else {}),
    }
    return {**identity, "status": status, "source_sha256": source_hash,
            "normalized_sha256": canonical_sha256(identity), "documents": documents,
            "received_at": received.isoformat(), "acceptance": acceptance, "encoding": encoding,
            "exhibit_status": exhibit_status, "exhibit_reason": exhibit_reason, "spans": spans,
            "document_candidates": [{"type": doc["type"], "sequence": doc["sequence"],
                                     "filename": doc["filename"], "description": doc["description"],
                                     "selection_reason": selection_reasons.get(doc["filename"], "not_selected")}
                                    for doc in documents],
            "allowed_event_kinds": [EVENTS[item] for item in EVENTS if item in items],
            "primary_event_kind": next((EVENTS[item] for item in PRECEDENCE if item in items), None),
            "item_disagreement": metadata_observed and declared != body_items,
            "body_items": sorted(body_items), "metadata_items": sorted(declared),
            "missing_declared_items": missing_declared_items,
            "omitted_spans": omitted, "truncated": bool(omitted)}


def map_cik_scope(
    cik,
    *,
    rows: list[dict],
    snapshot_id: str,
    universe: set[str],
    cutoff_at,
    aliases: dict[str, str] | None = None,
) -> dict:
    """Resolve one explicitly chosen, complete security-map snapshot as of cutoff."""
    cutoff, issuer, aliases = timestamp(cutoff_at), cik_id(cik), aliases or {}
    if not isinstance(snapshot_id, str) or not snapshot_id:
        raise ValueError("map snapshot identity is required")
    current = [row for row in rows if row.get("snapshot_id") == snapshot_id]
    if not current:
        return {"status": "snapshot_unavailable", "cik": issuer, "securities": []}
    receipt_times = {timestamp(row["available_at"]) for row in current}
    if len(receipt_times) != 1:
        raise ValueError("map snapshot has inconsistent receipt times")
    available_at = receipt_times.pop()
    if available_at > cutoff:
        return {"status": "snapshot_unavailable", "cik": issuer, "securities": []}
    selected = {}
    for row in current:
        ticker = aliases.get(row["ticker"], row["ticker"])
        if cik_id(row["cik"]) == issuer and ticker in universe:
            conflicts = {(cik_id(other["cik"]), other["security_id"]) for other in current
                         if aliases.get(other["ticker"], other["ticker"]) == ticker}
            if len(conflicts) != 1:
                return {"status": "ambiguous", "cik": issuer, "securities": []}
            selected[ticker] = {"ticker": ticker, "security_id": row["security_id"]}
    status = "outside_universe" if any(cik_id(row["cik"]) == issuer for row in current) else "unmapped"
    return {"status": "mapped" if selected else status, "cik": issuer,
            "map_snapshot_id": snapshot_id, "map_available_at": available_at.isoformat(),
            "securities": [selected[key] for key in sorted(selected)]}


def session_volume_fraction(observed_at, *, opens_at, closes_at) -> float:
    """Use caller-supplied admitted exchange schedule, including early closes."""
    opened, closed, observed = timestamp(opens_at), timestamp(closes_at), timestamp(observed_at)
    if closed <= opened:
        raise ValueError("invalid session schedule")
    return min(1.0, max(0.0, (observed - opened) / (closed - opened)))


def match_company_names(text: str, *, names: dict[str, str]) -> list[str]:
    """Exact casefolded whole-name matching; ambiguous names map to no security."""
    by_name = {}
    for ticker, name in names.items():
        if isinstance(name, str) and name.strip():
            by_name.setdefault(name.strip().casefold(), set()).add(ticker)
    return sorted({next(iter(tickers)) for name, tickers in by_name.items()
                   if len(tickers) == 1 and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text.casefold())})
