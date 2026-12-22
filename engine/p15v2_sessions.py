"""P27 step 2: which sessions count, decided from the calendar and the remote's history alone.

Nothing here accepts a price, a label or a score, so eligibility cannot depend on an outcome.
Every function is pure: the caller reads the remote and stores the rows.

What proves a commitment was on the remote before the open: a *receipt*, the time at which the
server itself recorded that the ref moved to a commit, together with that commit's content. A
commit's own author and committer dates are written by the sender and are never read here. The
receipts must form an unbroken chain from the creation of a ref used for nothing else, so a missing
or rewritten part is refused rather than read as an outage. ``completed_at`` is the sender's own
claim; only "before the open" is independently provable.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

from sim import nyse

MIN_NAMES = 80
FINAL_SESSIONS = 250
MAX_SKIPS = 28  # 10% of 278; the next one before the final session voids the test
DEADLINE_UTC = time(12)
FIRST_PREVIOUS = "0" * 64
NEW_YORK = ZoneInfo("America/New_York")


class CommitmentError(ValueError):
    """The commitment file, the remote's history or a recorded row is not what it must be."""


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= set("0123456789abcdef")


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None:
        raise CommitmentError(f"{name} has no timezone")
    return value.astimezone(timezone.utc)


# --- clock ------------------------------------------------------------------------------------

def session_end(session: date) -> datetime:
    return datetime.combine(session, nyse.session_close(session), NEW_YORK).astimezone(
        timezone.utc)


def next_open(session: date) -> datetime:
    return datetime.combine(nyse.next_session(session), time(9, 30), NEW_YORK).astimezone(
        timezone.utc)


def deadline(session: date) -> datetime:
    """Scoring must complete by 12:00 UTC on the day of the next open."""
    return datetime.combine(nyse.next_session(session), DEADLINE_UTC, timezone.utc)


@lru_cache(maxsize=4096)
def session_index(epoch: date, session: date) -> int:
    """One-based position on the exchange calendar, so a gap shows in the next commitment."""
    if not nyse.is_session(epoch) or not nyse.is_session(session) or session < epoch:
        raise CommitmentError(f"{session} is not a session on or after the epoch")
    index, day = 1, epoch
    while day < session:
        index, day = index + 1, nyse.next_session(day)
    return index


# --- commitments ------------------------------------------------------------------------------

@dataclass(frozen=True)
class Commitment:
    session: date
    index: int
    trace_sha256: str
    name_count: int  # names with a valid model value and both exposures, held names excluded
    rankable: bool   # False when the model gave every such name the same value
    completed_at: datetime
    previous_sha256: str

    def line(self) -> bytes:
        body = asdict(self) | {"session": self.session.isoformat(),
                               "completed_at": self.completed_at.isoformat()}
        return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def parse_commitments(content: bytes, epoch: date) -> tuple[Commitment, ...]:
    """Read the whole file, or refuse it: canonical lines, calendar index, unbroken hashes."""
    if content and not content.endswith(b"\n"):
        raise CommitmentError("the last commitment line is incomplete")
    result: list[Commitment] = []
    previous = FIRST_PREVIOUS
    for line in content.splitlines():
        try:
            body = json.loads(line)
            item = Commitment(**(body | {
                "session": date.fromisoformat(body["session"]),
                "completed_at": _aware(datetime.fromisoformat(body["completed_at"]),
                                       "completed_at")}))
        except (KeyError, TypeError, ValueError) as exc:
            raise CommitmentError("unreadable commitment line") from exc
        if (type(item.index) is not int or type(item.name_count) is not int
                or item.name_count < 0 or type(item.rankable) is not bool
                or not _is_sha256(item.trace_sha256) or item.line() != line):
            raise CommitmentError(f"commitment for {item.session} is malformed")
        if item.previous_sha256 != previous:
            raise CommitmentError(f"the hash chain breaks at {item.session}")
        if item.index != session_index(epoch, item.session) or (
                result and item.index <= result[-1].index):
            raise CommitmentError(f"commitment for {item.session} has the wrong index")
        result.append(item)
        previous = sha256(line)
    return tuple(result)


def append_commitment(content: bytes, epoch: date, session: date, *, trace_sha256: str,
                      name_count: int, rankable: bool, completed_at: datetime) -> bytes:
    """The file with one more line; the result is parsed again, so nothing invalid is written."""
    lines = content.splitlines()
    item = Commitment(session, session_index(epoch, session), trace_sha256, name_count, rankable,
                      _aware(completed_at, "completed_at"),
                      sha256(lines[-1]) if lines else FIRST_PREVIOUS)
    extended = content + item.line() + b"\n"
    parse_commitments(extended, epoch)
    return extended


# --- remote history ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RemoteReceipt:
    """One move of the commitment ref, as the server recorded it."""

    before: str | None  # commit the ref pointed to; None only when the ref was created
    after: str
    received_at: datetime  # the server's clock, never a commit date
    content: bytes  # the commitment file at ``after``


@dataclass(frozen=True)
class RemoteHistory:
    receipts: tuple[RemoteReceipt, ...]  # from the activation push that created the ref
    tip: str  # where the ref pointed when read, asked separately from the receipts
    observed_at: datetime  # the history is complete up to this moment


def _verified(history: RemoteHistory) -> list[tuple[datetime, bytes]]:
    observed_at = _aware(history.observed_at, "observed_at")
    states: list[tuple[datetime, bytes]] = []
    tip = None
    for receipt in history.receipts:
        received_at = _aware(receipt.received_at, "received_at")
        if receipt.before != tip:
            raise CommitmentError("the remote history has a gap")
        if received_at > observed_at or (states and received_at < states[-1][0]):
            raise CommitmentError("the remote history is out of order")
        if states and not receipt.content.startswith(states[-1][1]):
            raise CommitmentError("the commitment file was rewritten on the remote")
        states.append((received_at, receipt.content))
        tip = receipt.after
    if tip is None or tip != history.tip:
        raise CommitmentError("the remote history has a gap: it does not end at the ref")
    return states


# --- eligibility ------------------------------------------------------------------------------

@dataclass(frozen=True)
class SessionRow:
    session: date
    index: int
    state: str  # eligible | outage | thin
    reason: str
    trace_sha256: str | None
    name_count: int | None


def _classify_one(session: date, index: int, item: Commitment | None,
                  received_at: datetime | None) -> SessionRow:
    if item is None or received_at is None:
        return SessionRow(session, index, "outage", "no_commitment_before_open", None, None)
    if not session_end(session) < item.completed_at <= min(deadline(session), received_at):
        return SessionRow(session, index, "outage", "completed_outside_window", None, None)
    if item.name_count < MIN_NAMES:
        state, reason = "thin", "too_few_names"
    elif not item.rankable:
        state, reason = "thin", "constant_ranking"
    else:
        state, reason = "eligible", "committed"
    return SessionRow(session, index, state, reason, item.trace_sha256, item.name_count)


def classify(epoch: date, now: datetime, history: RemoteHistory,
             closures: frozenset[date] = frozenset()) -> tuple[SessionRow, ...]:
    """One row per session whose next open has passed and is covered by the history read.

    Each row uses only what the remote had received before that open, so running this later, or
    again, gives the same row. ``closures`` are unscheduled full-day market closures, the same set
    the labels use: a closed day is a skip even when scoring ran and committed on time, because no
    label can start from it.
    """
    if not all(map(nyse.is_session, closures)):
        raise CommitmentError("a closure is not a session on the exchange calendar")
    states = _verified(history)
    commitments = parse_commitments(states[-1][1], epoch)
    arrival: dict[date, tuple[Commitment, datetime]] = {}
    size, position = 0, 0
    for item in commitments:
        size += len(item.line()) + 1
        while len(states[position][1]) < size:
            position += 1
        arrival[item.session] = (item, states[position][0])
    known_until = min(_aware(now, "now"), _aware(history.observed_at, "observed_at"))
    rows: list[SessionRow] = []
    session = epoch
    session_index(epoch, epoch)  # refuses an epoch that is not a session
    while (opening := next_open(session)) <= known_until:
        item, received_at = arrival.get(session, (None, None))
        if received_at is not None and received_at >= opening:
            item, received_at = None, None
        rows.append(SessionRow(session, len(rows) + 1, "outage", "market_closed", None, None)
                    if session in closures
                    else _classify_one(session, len(rows) + 1, item, received_at))
        session = nyse.next_session(session)
    return tuple(rows)


def reconcile(recorded: Sequence[SessionRow], epoch: date, now: datetime, history: RemoteHistory,
              closures: frozenset[date] = frozenset()) -> tuple[SessionRow, ...]:
    """Rows still to be written. A recorded row that no longer follows is refused, not fixed.

    So a closure can be neither added nor withdrawn once its session's row is recorded.
    """
    rows = classify(epoch, now, history, closures)
    if tuple(recorded[:len(rows)]) != rows[:len(recorded)]:
        raise CommitmentError("a recorded session row disagrees with the history or closures")
    return rows[len(recorded):]


def lost_evidence(rows: Sequence[SessionRow], stored: Mapping[date, str]) -> tuple[date, ...]:
    """Committed sessions whose stored rows are missing or no longer hash to the commitment.

    Never an outage: the session keeps its place, and a look that covers it is blocked until
    the rows are restored.
    """
    return tuple(row.session for row in rows if row.trace_sha256 is not None
                 and stored.get(row.session) != row.trace_sha256)


@dataclass(frozen=True)
class Accrual:
    eligible: tuple[SessionRow, ...]  # at most FINAL_SESSIONS, in order
    skips: int  # outages and thin sessions before the last of them
    void_at: date | None  # the skip that broke the cap


def accrual(rows: Sequence[SessionRow]) -> Accrual:
    eligible: list[SessionRow] = []
    skips, void_at = 0, None
    for row in rows:
        if len(eligible) == FINAL_SESSIONS:
            break
        if row.state == "eligible":
            eligible.append(row)
            continue
        skips += 1
        if skips == MAX_SKIPS + 1:
            void_at = row.session
    return Accrual(tuple(eligible), skips, void_at)
