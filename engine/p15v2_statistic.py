"""P27 step 4: the registered statistic and its two looks.

``evaluate`` is the only entry point for a report. Until a look is reached and complete it returns
counts and the spread of the daily difference, never a mean, a sign or a t value; the stop look
adds only its decision when it says continue. Pure: the caller loads the rows and labels.
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

import numpy as np

from engine.lib.provenance import canonical_sha256
from engine.p15v2_labels import Decision, LabelState
from engine.p15v2_sessions import FINAL_SESSIONS, SessionRow, accrual, lost_evidence

STOP_SESSIONS = 120
BLOCK = 10
CRITICAL = 2.0
MAX_UNRESOLVED = 0.01


class StatisticError(ValueError):
    """Stored rows match their commitment but cannot be what an eligible session holds."""


def decisions_sha256(rows: Sequence[Mapping]) -> str:
    """The hash a commitment carries: every field of every row, in ticker order."""
    return canonical_sha256(sorted((dict(row) for row in rows), key=lambda row: row["ticker"]))


def _number(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def primary_rows(rows: Sequence[Mapping]) -> list[Mapping]:
    """Names in the test, in ticker order: valid score, rule rank and exposures, and not held."""
    chosen = [row for row in rows if not row["held"] and all(
        _number(row[name]) for name in ("champion_score", "rule_rank", "beta60", "vol60"))
        and row["vol60"] > 0]
    if len({row["ticker"] for row in rows}) != len(rows):
        raise StatisticError("a session holds a ticker twice")
    return sorted(chosen, key=lambda row: row["ticker"])


# --- one session ------------------------------------------------------------------------------

def average_ranks(values: np.ndarray) -> np.ndarray:
    _, inverse, counts = np.unique(values, return_inverse=True, return_counts=True)
    ends = np.cumsum(counts)
    return ((ends - counts + 1 + ends) / 2)[inverse]


def _unit(values: np.ndarray) -> np.ndarray:
    centred = values - values.mean()
    size = math.sqrt(float(centred @ centred))
    if size == 0:
        raise StatisticError("an eligible session has a constant ranking")
    return centred / size


def neutral(outcome: np.ndarray, exposures: Sequence[np.ndarray]) -> np.ndarray:
    """Residual on the exposures and an intercept; NaN outcomes stay NaN and do not enter the fit.

    Exposures are clipped at 1%/99% and standardised over every name, because that set is fixed
    before the open and which labels resolve is not.
    """
    columns = [np.ones(len(outcome))]
    for exposure in exposures:
        clipped = np.clip(exposure, *np.quantile(exposure, [0.01, 0.99]))
        columns.append((clipped - clipped.mean()) / (clipped.std() + 1e-12))
    design, known = np.column_stack(columns), np.isfinite(outcome)
    fit = np.linalg.lstsq(design[known], outcome[known], rcond=None)[0]
    return outcome - design @ fit


def worst_ranks(outcome: np.ndarray, weight: np.ndarray) -> np.ndarray:
    """Outcome ranks with each NaN placed so that ``weight @ ranks`` is as small as possible.

    Sending every missing name to the top or bottom is not always worst, because it also shifts
    the names it passes. Known names keep their order. In an optimal placement the missing names
    run from the largest weight (lowest) to the smallest, so one pass over the gaps between known
    names finds the exact minimum.
    """
    known, missing = np.flatnonzero(np.isfinite(outcome)), np.flatnonzero(np.isnan(outcome))
    order = known[np.argsort(outcome[known], kind="stable")]
    ranks = np.empty(len(outcome))
    ranks[known] = average_ranks(outcome[known])
    if not len(missing):
        return ranks
    missing = missing[np.argsort(-weight[missing], kind="stable")]
    gaps = np.arange(len(order) + 1)  # a gap is the number of known names below it
    lifted = np.append(np.cumsum(weight[order][::-1])[::-1], 0.0)
    values = outcome[order]
    lifted[1:-1][values[1:] == values[:-1]] = np.inf  # never split a tie
    best, choices = np.zeros(len(gaps)), []
    for below, name in enumerate(missing):
        reach = np.minimum.accumulate(best)
        source = np.maximum.accumulate(np.where(best == reach, gaps, 0))
        choices.append(source)
        best = reach + weight[name] * (gaps + below + 1) + lifted
    gap = int(np.argmin(best))
    for below in range(len(missing) - 1, -1, -1):
        ranks[missing[below]] = gap + below + 1
        ranks[order[gap:]] += 1
        gap = int(choices[below][gap])
    return ranks


@dataclass(frozen=True)
class SessionValue:
    difference: float  # champion rank IC minus rule rank IC, neutral labels
    champion_ic: float
    pairs: int
    unresolved: int


def session_value(rows: Sequence[Mapping], excess: Mapping[str, float | None]) -> SessionValue:
    """``excess`` gives each name's label, None when unresolved.

    Both numbers take their own worst case, so a missing label can help neither condition.
    """
    rows = primary_rows(rows)
    field = {name: np.array([row[name] for row in rows], dtype=float)
             for name in ("champion_score", "rule_rank", "beta60", "vol60")}
    champion = _unit(average_ranks(field["champion_score"]))
    advantage = champion - _unit(average_ranks(-field["rule_rank"]))
    outcome = np.array([math.nan if excess[row["ticker"]] is None else excess[row["ticker"]]
                        for row in rows], dtype=float)
    residual = neutral(outcome, (field["beta60"], np.log(field["vol60"])))
    return SessionValue(float(advantage @ _unit(worst_ranks(residual, advantage))),
                        float(champion @ _unit(worst_ranks(residual, champion))),
                        len(rows), int(np.isnan(outcome).sum()))


# --- looks ------------------------------------------------------------------------------------

def stop_look(differences: Sequence[float]) -> bool:
    """True when the test is hopeless at exactly 120 sessions. This look can never pass."""
    if len(differences) != STOP_SESSIONS:
        raise StatisticError(f"the stop look needs exactly {STOP_SESSIONS} sessions")
    return float(np.mean(differences)) <= 0


def final_look(differences: Sequence[float], champion_ics: Sequence[float]) -> dict:
    """The verdict at exactly 250 sessions, over 25 means of 10 consecutive sessions."""
    if len(differences) != FINAL_SESSIONS or len(champion_ics) != FINAL_SESSIONS:
        raise StatisticError(f"the final look needs exactly {FINAL_SESSIONS} sessions")
    blocks = np.asarray(differences, dtype=float).reshape(-1, BLOCK).mean(axis=1)
    mean = float(blocks.mean())
    error = float(blocks.std(ddof=1)) / math.sqrt(len(blocks))
    lower, champion_ic = mean - CRITICAL * error, float(np.mean(champion_ics))
    return {"passed": error > 0 and lower > 0 and champion_ic > 0, "mean_difference": mean,
            "standard_error": error, "t": mean / error if error > 0 else None,
            "lower_bound": lower, "mean_champion_ic": champion_ic, "blocks": len(blocks)}


def _look_inputs(prefix: Sequence[SessionRow], states: Mapping[date, dict]) -> str:
    return canonical_sha256([
        (row.session.isoformat(), row.trace_sha256, sorted(
            (ticker, state.state, state.label.receipt_sha256 if state.label else None)
            for ticker, state in states[row.session].items())) for row in prefix])


def evaluate(rows: Sequence[SessionRow], decisions: Mapping[date, Sequence[Mapping]],
             labels: Mapping[Decision, LabelState]) -> dict:
    """The one report. ``status`` is collecting, awaiting_labels, blocked, void, kill or pass.

    A look uses the first 120 or 250 eligible sessions however late it runs. A broken outage cap
    voids only looks whose last session comes after it, so the order of two events, not the time
    of the report, decides between void and kill.
    """
    progress = accrual(rows)
    lost = lost_evidence(rows, {day: decisions_sha256(item) for day, item in decisions.items()})
    states: dict[date, dict[str, LabelState]] = {}
    values: dict[date, SessionValue] = {}
    for row in progress.eligible:
        if row.session in lost:
            continue
        names = [item["ticker"] for item in primary_rows(decisions[row.session])]
        if len(names) != row.name_count:
            raise StatisticError(f"{row.session} does not hold its committed name count")
        found = {name: labels.get(Decision(row.session, name)) for name in names}
        if any(item is None or item.state == "pending" for item in found.values()):
            continue
        states[row.session] = found
        values[row.session] = session_value(decisions[row.session], {
            name: item.label.net_excess_return if item.label else None
            for name, item in found.items()})
    series = [value.difference for value in values.values()]
    report = {
        "status": "collecting", "reason": None, "eligible_sessions": len(progress.eligible),
        "skipped_sessions": progress.skips, "labelled_sessions": len(values),
        "pairs": sum(value.pairs for value in values.values()),
        "unresolved_pairs": sum(value.unresolved for value in values.values()),
        "lost_sessions": [day.isoformat() for day in lost], "stop_look": None, "final_look": None,
        "difference_sd": round(float(np.std(series, ddof=1)), 3) if len(series) > 1 else None}

    for size in (STOP_SESSIONS, FINAL_SESSIONS):
        prefix = progress.eligible[:size]
        reached = len(prefix) == size
        if progress.void_at and (not reached or progress.void_at < prefix[-1].session):
            return report | {"status": "void", "reason": "outage_cap"}
        if not reached:
            return report
        if any(day <= prefix[-1].session for day in lost):
            return report | {"status": "blocked", "reason": "evidence_lost"}
        if any(row.session not in values for row in prefix):
            return report | {"status": "awaiting_labels"}
        chosen = [values[row.session] for row in prefix]
        if sum(item.unresolved for item in chosen) > MAX_UNRESOLVED * sum(
                item.pairs for item in chosen):
            return report | {"status": "void", "reason": "unresolved_labels"}
        differences = [item.difference for item in chosen]
        inputs = {"sessions": size, "through": prefix[-1].session.isoformat(),
                  "inputs_sha256": _look_inputs(prefix, states)}
        if size == STOP_SESSIONS:
            hopeless = stop_look(differences)
            report["stop_look"] = inputs | {"decision": "kill" if hopeless else "continue"}
            if hopeless:
                return report | {"status": "kill", "reason": "stop_look"}
        else:
            verdict = final_look(differences, [item.champion_ic for item in chosen])
            report["final_look"] = inputs | verdict
            report |= {"status": "pass" if verdict["passed"] else "kill", "reason": "final_look"}
    return report
