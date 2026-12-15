"""agent_scored — pluggable, provider-agnostic strategy consuming agent scores.

Decouples agent/LLM trading analysis from core engine workflows:
- Consumes standardized point-in-time scored signals (from either a JSON feed
  written by any external agent flow or an in-DB policy trace) with strict
  ``as_of`` date boundaries.
- Restricts selection by default to catalyst/event strata (``mover``, ``event``,
  ``filing``) so LLMs are not asked to rank pure technical trend stocks.
- Fails soft cleanly (holds cash or ``fallback_ticker``) whenever the external
  agent flow is offline, stale, or retired — never blocking deterministic books.
"""
from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from engine.lib.util import table_exists

from .base import PortfolioView, Strategy, rebalance_orders, regime_risk_off

DEFAULT_ALLOWED_STRATA = ("mover", "event", "filing")
DEFAULT_MIN_EXCESS_BP = 25.0
DEFAULT_MAX_POSITIONS = 8
DEFAULT_MAX_WEIGHT = 0.15
DEFAULT_MAX_SIGNAL_AGE_DAYS = 3


def _parse_date(value: object) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _signals_from_file(path: Path, as_of: date, max_age_days: int) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    records = raw.get("signals", []) if isinstance(raw, dict) else raw
    if not isinstance(records, list):
        return []
    earliest = as_of - timedelta(days=max(0, max_age_days))
    by_date: dict[date, list[dict[str, Any]]] = {}
    for row in records:
        if not isinstance(row, dict):
            continue
        sig_date = _parse_date(row.get("as_of") or row.get("market_date"))
        if sig_date is None or sig_date > as_of or sig_date < earliest:
            continue
        by_date.setdefault(sig_date, []).append(row)
    if not by_date:
        return []
    return by_date[max(by_date)]


def _signals_from_db(con, policy_id: str, as_of: date, max_age_days: int) -> list[dict[str, Any]]:
    if not (
        table_exists(con, "agent_evaluation_traces")
        and table_exists(con, "agent_evaluation_decisions")
    ):
        return []
    earliest = as_of - timedelta(days=max(0, max_age_days))
    trace_row = con.execute(
        "SELECT id FROM agent_evaluation_traces "
        "WHERE policy_id = ? AND terminal_status = 'completed' "
        "AND market_date <= ? AND market_date >= ? "
        "ORDER BY market_date DESC, id DESC LIMIT 1",
        [policy_id, as_of, earliest],
    ).fetchone()
    if trace_row is None:
        return []
    rows = con.execute(
        "SELECT ticker, decision_payload FROM agent_evaluation_decisions WHERE trace_id = ?",
        [trace_row[0]],
    ).fetchall()
    out: list[dict[str, Any]] = []
    for ticker, payload_text in rows:
        try:
            payload = json.loads(payload_text) if isinstance(payload_text, str) else {}
        except ValueError:
            continue
        if not isinstance(payload, dict) or payload.get("scoring_status") == "unavailable":
            continue
        out.append({
            "ticker": ticker,
            "score": payload.get("expected_excess_bp_5"),
            "p_outperform": payload.get("p_outperform_5"),
            "action": payload.get("action") or payload.get("decision"),
            "stratum": payload.get("stratum"),
            "tradeable": payload.get("tradeable", True),
        })
    return out


class AgentScoredStrategy(Strategy):
    """Provider-agnostic strategy driven by standardized agent/LLM scores."""

    cadence = "daily"

    def generate_orders(self, con, pf: PortfolioView, as_of: date):
        p = pf.params
        fallback_ticker = p.get("fallback_ticker")
        fallback_targets = {fallback_ticker: 1.0} if isinstance(fallback_ticker, str) and fallback_ticker else {}

        if p.get("respect_regime", True) and regime_risk_off(con, as_of):
            return rebalance_orders(con, pf, as_of, fallback_targets)

        max_age = int(p.get("max_signal_age_days", DEFAULT_MAX_SIGNAL_AGE_DAYS))
        signal_file = p.get("signal_file")
        if isinstance(signal_file, str) and signal_file:
            signals = _signals_from_file(Path(signal_file), as_of, max_age)
        else:
            policy_id = str(p.get("policy_id", "p15-scoring-v1"))
            signals = _signals_from_db(con, policy_id, as_of, max_age)

        if not signals:
            # Fail soft when the external agent backend is offline or retired.
            return rebalance_orders(con, pf, as_of, fallback_targets)

        raw_strata = p.get("allowed_strata", DEFAULT_ALLOWED_STRATA)
        allowed_strata = set(raw_strata) if raw_strata is not None else None
        min_score = float(p.get("min_score_bp", DEFAULT_MIN_EXCESS_BP))
        max_positions = max(1, int(p.get("max_positions", DEFAULT_MAX_POSITIONS)))
        max_weight = min(1.0, max(0.01, float(p.get("max_weight", DEFAULT_MAX_WEIGHT))))

        ranked: list[tuple[float, str]] = []
        exits: set[str] = set()
        for row in signals:
            ticker = row.get("ticker")
            if not isinstance(ticker, str) or not ticker:
                continue
            action = str(row.get("action", "")).lower()
            score = _finite(row.get("score"))
            if action == "exit" or (score is not None and score < 0):
                exits.add(ticker)
                continue
            if row.get("tradeable") is False:
                continue
            if allowed_strata is not None:
                stratum = row.get("stratum")
                if stratum is not None and stratum not in allowed_strata:
                    continue
            if score is None or score < min_score:
                continue
            if action and action not in {"buy", "buy_candidate", "swing"}:
                continue
            ranked.append((score, ticker))

        ranked.sort(key=lambda item: (-item[0], item[1]))
        chosen = [ticker for _score, ticker in ranked[:max_positions] if ticker not in exits]
        if not chosen:
            return rebalance_orders(con, pf, as_of, fallback_targets)

        weight = min(max_weight, 1.0 / len(chosen))
        targets = {ticker: weight for ticker in chosen}
        if fallback_targets and (remainder := 1.0 - sum(targets.values())) > 0.02:
            if fallback_ticker not in targets:
                targets[fallback_ticker] = remainder
        return rebalance_orders(con, pf, as_of, targets)


def register() -> None:
    """Register ``agent_scored`` in ``sim.strategies.REGISTRY`` on demand."""
    from . import register_strategy

    register_strategy("agent_scored", AgentScoredStrategy)


register()
