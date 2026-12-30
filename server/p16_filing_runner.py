"""Reconstruct the frozen scope and source-bound requests of the retired filing study."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone

from engine import p16_filing_parser, p16_filing_sources, p16_screen_inputs
from engine.lib.provenance import canonical_sha256
from engine.lib.util import table_exists
from server import agent_model_client, p16_filing_client, p16_filing_store

POLICY_ID = p16_filing_client.POLICY_ID
DEFAULT_SEC_CALLER_INVENTORY = (
    {"consumer": "p15-events", "path": "tools/sec_edgar_capture.py",
     "transport": "direct", "activation": "scheduled"},
    {"consumer": "p16-filings", "path": "engine/p16_filing_sources.py",
     "transport": "host_dispatch", "activation": "inert"},
    {"consumer": "p16-textlab", "path": "farm/replay/sources.py",
     "transport": "direct", "activation": "inert"},
)
SEC_CALLER_INVENTORY = DEFAULT_SEC_CALLER_INVENTORY
class FilingRunError(ValueError):
    """A W3 input, identity, or persisted state is unusable."""
def _utc(value, *, database_value: bool = False) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (TypeError, ValueError, AttributeError) as exc:
            raise FilingRunError("filing runner timestamp is invalid") from exc
    if parsed.utcoffset() is None and not database_value:
        raise FilingRunError("filing runner timestamp requires a timezone")
    if parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
def sec_caller_inventory() -> list[dict]:
    """Return the explicit repository SEC-network inventory used by the gate."""
    return [dict(item) for item in SEC_CALLER_INVENTORY]
def readiness(*, environ=None) -> dict:
    """Describe the historical dispatch prerequisite, not producer availability."""
    if p16_filing_sources.configured_user_agent(environ) is None:
        return {"status": "unconfigured", "sec_requests": 0, "model_calls": 0}
    conflicts = sorted(
        item["consumer"] for item in SEC_CALLER_INVENTORY
        if item["activation"] == "scheduled" and item["transport"] != "host_dispatch"
    )
    if conflicts:
        return {"status": "shared_dispatch_required", "sec_requests": 0, "model_calls": 0,
                "conflicting_callers": conflicts}
    return {"status": "ready", "sec_requests": 0, "model_calls": 0}
def _p15_snapshot(con, cutoff: datetime) -> dict | None:
    if not table_exists(con, "p15_scoring_runs"):
        return None
    row = con.execute(
        "SELECT id,market_date,universe_payload,universe_sha256,"
        "timezone('UTC',completed_at AT TIME ZONE current_setting('TimeZone')) "
        "FROM p15_scoring_runs WHERE status='completed' AND "
        "completed_at AT TIME ZONE current_setting('TimeZone')<=? "
        "ORDER BY completed_at DESC,id DESC LIMIT 1", [cutoff],
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row[2])
    except (TypeError, ValueError) as exc:
        raise FilingRunError("retained P15 universe is invalid") from exc
    bundle_sha = payload.get("bundle_sha256")
    body = {key: value for key, value in payload.items() if key != "bundle_sha256"}
    if row[3] != canonical_sha256(payload) or bundle_sha != canonical_sha256(body):
        raise FilingRunError("retained P15 universe identity differs")
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("ticker"), str)
            for item in candidates):
        raise FilingRunError("retained P15 universe is invalid")
    return {"run_id": int(row[0]), "market_date": row[1].isoformat(), "universe_sha256": row[3],
            "completed_at": _utc(row[4], database_value=True).isoformat(),
            "tickers": sorted({item["ticker"] for item in candidates})}
def _mapped_filing_universe(
    con, map_snapshot, security_rows, map_sha256, market_date, tickers, cutoff, aliases, liquidity
) -> dict:
    ciks = sorted(map_snapshot["cik_tickers"])
    universe = {}
    for cik in ciks:
        mapped = p16_filing_parser.map_cik_scope(
            cik,
            rows=security_rows,
            snapshot_id=map_sha256,
            universe=tickers,
            cutoff_at=cutoff,
            aliases=aliases,
        )
        if mapped["status"] != "mapped":
            continue
        selected = mapped["securities"]
        if any(item["security_id"] not in liquidity for item in selected):
            raise FilingRunError("primary security liquidity is unavailable")
        volumes = {
            item["security_id"]: liquidity[item["security_id"]]["median_dollar_volume_60d"]
            for item in selected
        }
        liquidity_lineage = {
            item["security_id"]: liquidity[item["security_id"]]["price_rows_sha256"]
            for item in selected
        }
        primary = min(volumes, key=lambda security_id: (-volumes[security_id], security_id))
        entered_at = cutoff
        if table_exists(con, "p16_filing_scans"):
            prior = con.execute(
                "SELECT universe_json FROM p16_filing_scans WHERE policy_id=? AND started_at<=? "
                "ORDER BY started_at DESC LIMIT 1",
                [POLICY_ID, cutoff.replace(tzinfo=None)],
            ).fetchone()
            prior_scope = None if prior is None else json.loads(prior[0]).get(cik)
            if prior_scope:
                entered_at = _utc(prior_scope["entered_at"])
        universe[cik] = {
            "entered_at": entered_at.isoformat(),
            "securities": sorted(volumes),
            "security_tickers": {item["security_id"]: item["ticker"] for item in selected},
            "primary_security_id": primary,
            "selection_sha256": canonical_sha256(
                {
                    "map_sha256": map_sha256,
                    "market_date": market_date.isoformat(),
                    "cutoff_at": cutoff.isoformat(),
                    "aliases": aliases,
                    "liquidity": liquidity_lineage,
                }
            ),
        }
    return universe


def frozen_scope(
    con, *, market_date: date, scan_started_at: datetime, map_sha256: str,
    aliases: dict[str, str] | None = None,
) -> dict:
    """Freeze latest cutoff-bounded P15/template names into CIK/security scope."""
    cutoff = _utc(scan_started_at)
    p15 = _p15_snapshot(con, cutoff)
    screen = p16_screen_inputs.screen_as_known(
        con, market_date, information_cutoff_at=cutoff,
    )
    tickers = set(() if p15 is None else p15["tickers"])
    if screen["status"] == "available":
        tickers.update(row["ticker"] for row in screen["rows"] if row.get("passes_template"))
    if not tickers:
        return {"status": "universe_unavailable", "universe": {}, "p15": p15,
                "screen": screen}
    if not isinstance(map_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", map_sha256) is None:
        raise FilingRunError("filing security map identity is invalid")
    receipt = con.execute(
        "SELECT endpoint,received_at,content_type,response_body,response_size_bytes "
        "FROM source_response_receipts WHERE source='sec-edgar' AND dataset='ticker_map' "
        "AND response_sha256=? AND http_status=200 AND received_at<=? "
        "ORDER BY received_at DESC LIMIT 1", [map_sha256, cutoff.replace(tzinfo=None)],
    ).fetchone()
    if receipt is None:
        raise FilingRunError("retained filing security map is unavailable")
    body = bytes(receipt[3])
    if hashlib.sha256(body).hexdigest() != map_sha256:
        raise FilingRunError("retained filing security map identity differs")
    received = _utc(receipt[1], database_value=True)
    map_snapshot = p16_filing_sources.parse_ticker_map(p16_filing_sources.SecResponse(
        200, receipt[2], {}, body, received, received, receipt[0], int(receipt[4]), True))
    if p16_filing_sources.ticker_map_status(map_snapshot, at=cutoff) != "ready":
        return {"status": "map_stale", "universe": {}, "p15": p15, "screen": screen}
    aliases = aliases or {}
    if not isinstance(aliases, dict) or any(not isinstance(key, str) or not isinstance(value, str)
                                            for key, value in aliases.items()):
        raise FilingRunError("cutoff-bounded filing security master is unavailable")
    canonical_tickers = {aliases.get(ticker, ticker) for ticker in tickers}
    try:
        liquidity = p16_screen_inputs.security_liquidity_as_known(
            con, canonical_tickers, market_date=market_date, information_cutoff_at=cutoff)
    except ValueError as exc:
        raise FilingRunError(str(exc)) from exc
    required_aliases = {aliases[ticker] for ticker in tickers if ticker in aliases}
    if not required_aliases <= set(liquidity):
        raise FilingRunError("cutoff-bounded filing security master is unavailable")
    security_rows = [{"cik": cik, "ticker": ticker, "security_id": aliases.get(ticker, ticker),
                      "snapshot_id": map_sha256, "available_at": map_snapshot["received_at"]}
                     for cik, values in map_snapshot["cik_tickers"].items()
                     for ticker in values if aliases.get(ticker, ticker) in liquidity]
    universe = _mapped_filing_universe(
        con, map_snapshot, security_rows, map_sha256, market_date, tickers, cutoff,
        aliases, liquidity,
    )
    return {"status": "ready" if universe else "map_unavailable", "universe": universe,
            "map_sha256": map_sha256, "p15": p15, "screen": screen,
            "scope_sha256": canonical_sha256({"universe": universe, "map_sha256": map_sha256,
                                               "p15": p15, "screen": screen})}
def _work(con, work_id: str) -> dict:
    cursor = con.execute(
        "SELECT work_id,policy_id,accession,security_id,session_date,input_json,status "
        "FROM p16_filing_work_events WHERE work_id=? ORDER BY sequence DESC LIMIT 1", [work_id],
    )
    row = cursor.fetchone()
    if row is None:
        raise FilingRunError("filing score work is unavailable")
    return dict(zip((item[0] for item in cursor.description), row, strict=True))
def build_input(con, work: dict, *, cutoff_at: datetime) -> dict:
    """Build one exact filing/security request from immutable retained state."""
    work_input = json.loads(work["input_json"])
    try:
        row = p16_filing_store.verified_score_bundle(
            con, bundle_sha256=work_input.get("bundle_sha256"),
            policy_id=work["policy_id"], accession=work["accession"],
        )
    except ValueError as exc:
        raise FilingRunError(str(exc)) from exc
    normalized, scope = row["normalized"], row["universe"][row["cik"]]
    ticker = scope["security_tickers"].get(work["security_id"])
    spans = normalized.get("spans")
    if not ticker or not isinstance(spans, list) or not spans:
        raise FilingRunError("filing model evidence is unavailable")
    published, available, ingested = (_utc(row[key], database_value=True).isoformat()
                                      for key in ("accepted_at", "available_at", "ingested_at"))
    evidence = [{**{key: span[key] for key in (
        "evidence_id", "text", "source_sha256", "filename", "parser_version",
        "normalized_sha256", "start", "end")}, "published_at": published,
        "available_at": available, "ingested_at": ingested} for span in spans]
    items = set(normalized.get("items", ()))
    allowed_kinds = [p16_filing_parser.EVENTS[item] for item in p16_filing_parser.PRECEDENCE
                     if item in items]
    cutoff = _utc(cutoff_at).isoformat()
    payload = {
        "schema_version": 1, "policy_id": POLICY_ID, "call_id": work["work_id"],
        "model_identity": p16_filing_client.identity(), "accession": work["accession"],
        "cik": row["cik"], "issuer_id": f"sec-cik:{row['cik']}",
        "security_id": work["security_id"], "ticker": ticker,
        "information_cutoff_at": cutoff, "current_decision_time": cutoff,
        "expected_entry_rule": p16_filing_client.ENTRY_RULE,
        "source_bundle_sha256": work_input["bundle_sha256"], "evidence": evidence,
        "allowed_evidence_ids": [item["evidence_id"] for item in evidence],
        "allowed_event_kinds": allowed_kinds,
        "text_completeness": {"status": "truncated" if normalized.get("truncated")
                              else "primary_only" if row["status"] == "primary_only" else "full",
                              "exhibit_status": row["exhibit_status"]},
        "previous_guidance": normalized.get("previous_guidance"),
        "consensus": normalized.get("consensus"),
        "comparable_consensus": bool(normalized.get("comparable_consensus")),
        "company_consensus_statement": bool(normalized.get("company_consensus_statement")),
        "company_consensus_evidence_ids": normalized.get("company_consensus_evidence_ids", []),
        "company_consensus_context": normalized.get("company_consensus_context"),
        "held": work["security_id"] in normalized.get("held_security_ids", []),
        "tradeable": False, "reason": "shadow_only",
        "underlying_p15_gates": normalized.get("underlying_p15_gates", []),
        "prior_market_context": normalized.get("prior_market_context", {}),
    }
    return p16_filing_client.validate_input(payload)
def _validate_identity(result, request: dict) -> None:
    if not isinstance(result, p16_filing_client.FilingConnectorResult):
        raise FilingRunError("filing model result is invalid")
    expected = p16_filing_client.identity()
    observed = {"model": result.model, "model_version": result.model_version,
                "upstream_model_family": result.upstream_model_family,
                "model_catalog_entry_sha256": result.model_catalog_entry_sha256,
                "proxy_version": result.proxy_version, "proxy_source_sha256": result.proxy_source_sha256,
                "traecli_runtime_reviewed": agent_model_client.traecli_runtime_matches(
                    expected, result.traecli_runtime)}
    required = {"model": expected["model"], "model_version": expected["model_version"],
                "upstream_model_family": expected["upstream_model_family"],
                "model_catalog_entry_sha256": expected["model_catalog_entry_sha256"],
                "proxy_version": expected["required_proxy_version"],
                "proxy_source_sha256": expected["required_proxy_source_sha256"],
                "traecli_runtime_reviewed": True}
    if observed != required or result.request_sha256 != canonical_sha256(request):
        raise FilingRunError("filing model identity differs")
