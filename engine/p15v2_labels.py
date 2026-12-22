"""P27 step 3: five-session labels from one settled, single-basis provider response.

``label_state`` is the only readiness rule. The writer and the checker both call it with the same
receipts, so they cannot disagree about when a label is due. Every function is pure: the caller
fetches, stores receipts as they are captured and stores the returned rows. No price is adjusted or
filled in here: a response that is not already on one split basis is held, not repaired.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime
from functools import lru_cache

from engine.lib.data_quality import OHLC, price_bar_reasons, split_like_factor
from engine.lib.provenance import canonical_sha256
from engine.p15v2_sessions import session_end
from sim import nyse

HORIZON = 5
SETTLE_SESSIONS = 3
UNRESOLVED_SESSIONS = 20
SIDE_COST = 0.001  # 20 bp round trip
# engine.verify_prices' registered tolerance, equal by test. Importing it would pin the database,
# collection and archive code with this module.
TOLERANCE_BP = 10.0
TOLERANCE_ABS_USD = 0.01

Bar = tuple[float, float, float, float, float]  # open, high, low, close, volume
Bars = Mapping[date, Bar]


@dataclass(frozen=True)
class Decision:
    session: date
    ticker: str


@dataclass(frozen=True)
class Absence:
    """Outside evidence that a name stopped trading; a missing bar alone is never enough."""

    kind: str  # "halted" (effective: the halt) or "delisted" (effective: the directory drop)
    effective: date
    source: str


@dataclass(frozen=True)
class Receipt:
    """One provider response for a name and SPY, with the store's bars as they stood then."""

    ticker: str
    source: str
    response_sha256: str
    captured_at: datetime
    bars: Bars
    spy: Bars
    store_bars: Bars
    store_spy: Bars
    splits: tuple[tuple[str, date, float], ...] = ()  # ticker, ex-date, new shares per old
    absence: Absence | None = None


@dataclass(frozen=True)
class Label:
    kind: str  # complete | last_available_close | missing_entry
    entry_date: date
    exit_date: date
    entry_open: float
    exit_close: float
    spy_entry_open: float
    spy_exit_close: float
    net_excess_return: float
    receipt_sha256: str


@dataclass(frozen=True)
class LabelState:
    state: str  # pending | terminal | unresolved
    reason: str
    label: Label | None = None


@dataclass(frozen=True)
class Revision:
    receipt_sha256: str
    net_excess_return: float


class _Held(Exception):
    """This receipt cannot give a label; a later one may."""


def receipt_sha256(receipt: Receipt) -> str:
    body = asdict(receipt)
    for name in ("bars", "spy", "store_bars", "store_spy"):
        body[name] = sorted((day.isoformat(), *row) for day, row in body[name].items())
    body["captured_at"] = receipt.captured_at.isoformat()
    body["splits"] = [(ticker, day.isoformat(), ratio) for ticker, day, ratio in receipt.splits]
    if receipt.absence is not None:
        body["absence"]["effective"] = receipt.absence.effective.isoformat()
    return canonical_sha256(body)


def within_tolerance(left: float, right: float) -> bool:
    return (abs(left - right) / right * 10_000 <= TOLERANCE_BP
            or abs(left - right) < TOLERANCE_ABS_USD)


@lru_cache(maxsize=4096)
def _days(session: date, closures: frozenset[date]) -> tuple[date, ...]:
    """The decision session, then every session up to the unresolved limit.

    ``closures`` are unscheduled full-day market closures announced after activation; the
    session calendar itself is never edited.
    """
    if not nyse.is_session(session) or not all(map(nyse.is_session, closures)):
        raise ValueError("a decision or closure date is not on the exchange calendar")
    days = [session]
    while len(days) <= HORIZON + UNRESOLVED_SESSIONS:
        day = nyse.next_session(days[-1])
        while day in closures:
            day = nyse.next_session(day)
        days.append(day)
    return tuple(days)


# --- one receipt ------------------------------------------------------------------------------

def _traded(bars: Bars, window: Sequence[date]) -> dict[date, Bar]:
    """The window's bars with volume. A malformed bar holds the label; it is never dropped."""
    result = {}
    for day, row in bars.items():
        if not window[0] <= day <= window[-1]:
            continue
        if day not in window:
            raise _Held("off_calendar_bar")
        if price_bar_reasons(dict(zip((*OHLC, "volume"), row, strict=True))):
            raise _Held("invalid_bar")
        if row[4] > 0:
            result[day] = row
    return result


def _require_one_basis(bars: Mapping[date, Bar], ex_date: date, ratio: float) -> None:
    """Refuse closes that jump by the split ratio instead of running through it.

    A jump counts as the split when it is nearer the recorded ratio than no change, so a real
    move on the ex-date is kept. For split-sized ratios every other day is checked too, in both
    directions, because a provider can adjust only part of the history.
    """
    size, days = math.log(ratio), sorted(bars)
    for before, after in zip(days, days[1:], strict=False):
        jump = math.log(bars[before][3] / bars[after][3])
        at_split = before < ex_date <= after
        if at_split and abs(jump - size) <= abs(jump):
            raise _Held("split_not_on_one_basis")
        if not at_split and split_like_factor(ratio) is not None and (
                min(abs(jump - size), abs(jump + size)) <= abs(jump)):
            raise _Held("split_not_on_one_basis")


def _confirmed(receipt: Receipt, traded: Mapping[date, Bar], first_missing: date,
               last_needed: date) -> bool:
    if any(day > last_needed for day in traded):
        return True  # it traded again, so the gap was a halt
    absence = receipt.absence
    if absence is None or not absence.source:
        return False
    latest = {"delisted": receipt.captured_at.date(), "halted": first_missing}.get(absence.kind)
    return latest is not None and max(traded) <= absence.effective <= latest


def _measure(days: Sequence[date], receipt: Receipt) -> Label:
    window = days[: HORIZON + SETTLE_SESSIONS + 1]
    previous, entry, last = window[0], window[1], window[HORIZON]
    spy = _traded(receipt.spy, window)
    if set(spy) != set(window):
        raise _Held("spy_incomplete")
    bars = _traded(receipt.bars, window)
    if previous not in bars:
        raise _Held("incomplete_window")
    for ticker, ex_date, ratio in receipt.splits:
        if ticker not in (receipt.ticker, "SPY") or not (math.isfinite(ratio) and ratio > 0):
            raise _Held("unreadable_split")
        if previous < ex_date <= window[-1] and ratio != 1:
            _require_one_basis(spy if ticker == "SPY" else bars, ex_date, ratio)

    if entry not in bars:
        kind, start, end, missing = "missing_entry", previous, previous, entry
    elif last not in bars:
        end = max(day for day in bars if day <= last)
        kind, start, missing = "last_available_close", entry, window[window.index(end) + 1]
    else:
        kind, start, end, missing = "complete", entry, last, None
    if missing is not None and not _confirmed(receipt, bars, missing,
                                              entry if kind == "missing_entry" else last):
        raise _Held("absence_not_confirmed")

    price, benchmark = bars[start][3 if kind == "missing_entry" else 0], spy[start][0]
    store, store_spy = receipt.store_bars, receipt.store_spy
    used = [(bars, store, end, 3), (spy, store_spy, end, 3)]
    if kind != "missing_entry":
        used += [(bars, store, start, 0), (spy, store_spy, start, 0)]
    if any(day not in stored or not stored[day][field] or stored[day][4] <= 0
           or not within_tolerance(stored[day][field], own[day][field])
           for own, stored, day, field in used):
        raise _Held("store_disagrees")
    if missing is not None and any(
            day in store and store[day][4] > 0
            for day in window if missing <= day <= (entry if kind == "missing_entry" else last)):
        raise _Held("store_disagrees")
    if kind == "missing_entry":  # never bought: no return on either side, as in v1
        benchmark = spy[end][3]
    cost = (1 - SIDE_COST) / (1 + SIDE_COST)
    excess = cost * (bars[end][3] / price - spy[end][3] / benchmark)
    return Label(kind, start, end, price, bars[end][3], benchmark, spy[end][3], excess,
                 receipt_sha256(receipt))


# --- the one readiness rule -------------------------------------------------------------------

def label_state(decision: Decision, now: datetime, receipts: Iterable[Receipt],
                closures: frozenset[date] = frozenset()) -> LabelState:
    """``pending``, ``terminal`` or ``unresolved``, from the receipts captured by ``now``.

    The earliest settled receipt that passes every check is the label for good. A name with none
    when 20 sessions have passed since the exit is unresolved for good, so a later repair cannot
    choose which names are rescued.
    """
    receipts = tuple(receipts)
    if any(receipt.ticker != decision.ticker for receipt in receipts):
        raise ValueError(f"a receipt is not for {decision.ticker}")
    days = _days(decision.session, closures)
    settled = session_end(days[HORIZON + SETTLE_SESSIONS])
    final = session_end(days[HORIZON + UNRESOLVED_SESSIONS])
    if now < settled:
        return LabelState("pending", "not_settled")
    reason = "no_settled_receipt"
    for receipt in sorted((item for item in receipts
                           if settled <= item.captured_at <= min(now, final)),
                          key=lambda item: (item.captured_at, item.response_sha256)):
        try:
            return LabelState("terminal", "settled", _measure(days, receipt))
        except _Held as held:
            reason = str(held)
    return LabelState("pending" if now <= final else "unresolved", reason)


def write_labels(recorded: Mapping[Decision, LabelState], decisions: Iterable[Decision],
                 now: datetime, receipts: Mapping[Decision, Sequence[Receipt]],
                 closures: frozenset[date] = frozenset()) -> dict[Decision, LabelState]:
    """The rows to append now. A recorded label is never recomputed or replaced."""
    due = {decision: label_state(decision, now, receipts.get(decision, ()), closures)
           for decision in decisions if decision not in recorded}
    return {decision: state for decision, state in due.items() if state.state != "pending"}


def check_labels(recorded: Mapping[Decision, LabelState], decisions: Iterable[Decision],
                 now: datetime, receipts: Mapping[Decision, Sequence[Receipt]],
                 closures: frozenset[date] = frozenset()) -> tuple[tuple[Decision, str], ...]:
    """Every recorded or missing label that ``label_state`` does not support at ``now``."""
    problems = []
    for decision in decisions:
        expected = label_state(decision, now, receipts.get(decision, ()), closures)
        actual = recorded.get(decision)
        if actual is None:
            if expected.state != "pending":
                problems.append((decision, "missing"))
        elif expected.state == "pending":
            problems.append((decision, "written_too_early"))
        elif actual != expected:
            problems.append((decision, "differs"))
    return tuple(problems)


def revisions(decision: Decision, recorded: LabelState, receipts: Iterable[Receipt],
              closures: frozenset[date] = frozenset()) -> tuple[Revision, ...]:
    """Later valid receipts that would give another value. Reported; the label stays."""
    if recorded.label is None:
        return ()
    days, found = _days(decision.session, closures), []
    settled = session_end(days[HORIZON + SETTLE_SESSIONS])
    for receipt in sorted(receipts, key=lambda item: (item.captured_at, item.response_sha256)):
        if receipt.captured_at < settled:
            continue
        try:
            label = _measure(days, receipt)
        except _Held:
            continue
        if label.net_excess_return != recorded.label.net_excess_return:
            found.append(Revision(label.receipt_sha256, label.net_excess_return))
    return tuple(found)
