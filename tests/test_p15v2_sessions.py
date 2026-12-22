"""P27 step 2: commitments, the reconciler and eligibility, against a real temporary Git remote."""
from __future__ import annotations

import inspect
import os
import subprocess
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from engine import p15v2_sessions as sessions

UTC = timezone.utc
EPOCH = date(2027, 2, 8)  # a Monday
NAME = "commitments.jsonl"
REF = "refs/heads/commitments"


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


class Remote:
    """A bare repository whose own reflog plays the server's clock.

    A push sets the reflog time and the commit time separately, so a test can forge the commit
    date (which the sender controls) while the receipt time stays honest.
    """

    def __init__(self, root):
        self.bare, self.work = root / "remote.git", root / "work"
        self._git(root, "init", "-q", "--bare", str(self.bare))
        self._git(self.bare, "config", "core.logAllRefUpdates", "always")
        self._git(root, "init", "-q", str(self.work))
        self.content = b""
        self.commit(_at(EPOCH, 0))  # activation creates the ref with an empty file
        self.push(_at(EPOCH, 0))

    @staticmethod
    def _git(cwd, *args, when: datetime | None = None) -> bytes:
        stamp = (when or datetime(2027, 1, 1, tzinfo=UTC)).isoformat()
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
               "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
        return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                              capture_output=True, timeout=30).stdout

    def commit(self, committed_at: datetime) -> None:
        (self.work / NAME).write_bytes(self.content)
        self._git(self.work, "add", NAME)
        self._git(self.work, "commit", "-q", "-m", "commitment", when=committed_at)

    def push(self, received_at: datetime, *flags: str) -> None:
        self._git(self.work, "push", "-q", *flags, str(self.bare), f"HEAD:{REF}",
                  when=received_at)

    def run(self, session: date, *, names=120, rankable=True, completed_at=None,
            received_at=None, committed_at=None) -> None:
        """One scoring run: append the line, commit it and push it."""
        following = sessions.nyse.next_session(session)
        completed_at = completed_at or _at(following, 3)
        self.content = sessions.append_commitment(
            self.content, EPOCH, session, trace_sha256=_hash(session), name_count=names,
            rankable=rankable, completed_at=completed_at)
        self.commit(committed_at or completed_at)
        self.push(received_at or completed_at + timedelta(minutes=1))

    def history(self, observed_at: datetime) -> sessions.RemoteHistory:
        lines = self._git(self.bare, "reflog", "show", "--date=unix", "--format=%H %gd",
                          REF).decode().splitlines()[::-1]
        receipts, before = [], None
        for line in lines:
            commit, selector = line.split(" ", 1)
            received = datetime.fromtimestamp(int(selector.split("{")[1].rstrip("}")), UTC)
            receipts.append(sessions.RemoteReceipt(
                before, commit, received, self._git(self.bare, "show", f"{commit}:{NAME}")))
            before = commit
        tip = self._git(self.bare, "rev-parse", REF).decode().strip()
        return sessions.RemoteHistory(tuple(receipts), tip, observed_at)


def _hash(session: date) -> str:
    return sessions.sha256(session.isoformat().encode())


def _days(count: int) -> list[date]:
    days = [EPOCH]
    while len(days) < count:
        days.append(sessions.nyse.next_session(days[-1]))
    return days


@pytest.fixture
def remote(tmp_path):
    return Remote(tmp_path)


def _states(remote, days, *, now=None):
    now = now or sessions.next_open(days[-1])
    return [(row.state, row.reason) for row in sessions.classify(EPOCH, now, remote.history(now))]


def test_on_time_sessions_are_eligible_and_a_session_waits_for_its_open(remote):
    days = _days(3)
    for day in days:
        remote.run(day)
    assert _states(remote, days) == [("eligible", "committed")] * 3
    before = sessions.next_open(days[-1]) - timedelta(seconds=1)
    assert len(_states(remote, days, now=before)) == 2


@pytest.mark.parametrize("down", [1, 6])
def test_host_down_yields_outages_written_later_and_exposed_by_the_next_index(remote, down):
    days = _days(down + 2)
    remote.run(days[0])
    first = sessions.reconcile((), EPOCH, sessions.next_open(days[0]),
                               remote.history(sessions.next_open(days[0])))
    remote.run(days[-1])
    now = sessions.next_open(days[-1])
    added = sessions.reconcile(first, EPOCH, now, remote.history(now))
    assert [row.state for row in added] == ["outage"] * down + ["eligible"]
    lines = sessions.parse_commitments(remote.content, EPOCH)
    assert [line.index for line in lines] == [1, down + 2]
    assert sessions.reconcile(first + added, EPOCH, now, remote.history(now)) == ()


def test_a_late_run_is_an_outage_even_when_it_reaches_the_remote_before_the_open(remote):
    days = _days(1)
    remote.run(days[0], completed_at=_at(date(2027, 2, 9), 12, 1))
    assert _states(remote, days) == [("outage", "completed_outside_window")]


def test_the_deadline_itself_is_on_time_and_a_completion_before_the_close_is_not(remote):
    days = _days(2)
    remote.run(days[0], completed_at=_at(date(2027, 2, 9), 12))
    remote.run(days[1], completed_at=_at(days[1], 20, 59))
    assert _states(remote, days) == [("eligible", "committed"),
                                     ("outage", "completed_outside_window")]


def test_a_backdated_commit_pushed_after_the_open_proves_nothing(remote):
    days = _days(1)
    opening = sessions.next_open(days[0])
    remote.run(days[0], committed_at=_at(date(2027, 2, 9), 3), received_at=opening)
    dates = remote._git(remote.bare, "log", "-1", "--format=%cI", REF).decode()
    assert datetime.fromisoformat(dates.strip()) < opening
    assert _states(remote, days, now=opening + timedelta(days=1))[0] == (
        "outage", "no_commitment_before_open")


def test_an_unpushed_commitment_stays_an_outage_after_it_arrives(remote):
    days = _days(2)
    remote.run(days[0])
    remote.content = sessions.append_commitment(
        remote.content, EPOCH, days[1], trace_sha256=_hash(days[1]), name_count=120,
        rankable=True, completed_at=_at(date(2027, 2, 10), 3))
    remote.commit(_at(date(2027, 2, 10), 3))
    now = sessions.next_open(days[1])
    rows = sessions.classify(EPOCH, now, remote.history(now))
    assert [row.state for row in rows] == ["eligible", "outage"]
    remote.push(now + timedelta(hours=2))
    later = now + timedelta(hours=3)
    assert sessions.reconcile(rows, EPOCH, later, remote.history(later)) == ()


def test_too_few_names_or_a_constant_ranking_is_thin(remote):
    days = _days(3)
    remote.run(days[0], names=79)
    remote.run(days[1], rankable=False)
    remote.run(days[2], names=80)
    assert _states(remote, days) == [("thin", "too_few_names"), ("thin", "constant_ranking"),
                                     ("eligible", "committed")]


def test_history_not_read_past_the_open_holds_the_session_instead_of_calling_an_outage(remote):
    days = _days(1)
    remote.run(days[0])
    now = sessions.next_open(days[0]) + timedelta(days=1)
    stale = remote.history(sessions.next_open(days[0]) - timedelta(minutes=1))
    assert sessions.classify(EPOCH, now, stale) == ()


def test_a_rewritten_remote_or_a_missing_receipt_is_refused(remote):
    days = _days(3)
    for day in days:
        remote.run(day)
    now = sessions.next_open(days[-1])
    history = remote.history(now)
    kept = history.receipts
    for partial in (kept[:1] + kept[2:], kept[1:], kept[:-1], ()):
        with pytest.raises(sessions.CommitmentError, match="gap"):
            sessions.classify(EPOCH, now, replace(history, receipts=partial))
    remote.content = remote.content.replace(b'"name_count":120', b'"name_count":119', 1)
    remote.commit(now)
    remote.push(now + timedelta(minutes=1), "--force")
    later = now + timedelta(minutes=2)
    with pytest.raises(sessions.CommitmentError, match="rewritten"):
        sessions.classify(EPOCH, later, remote.history(later))


def test_a_closed_market_day_is_a_skip_whether_or_not_scoring_ran(remote):
    days = _days(5)
    for day in (days[0], days[1], days[3]):  # scoring ran on days[1], not on days[2]
        remote.run(day)
    now, closed = sessions.next_open(days[4]), frozenset({days[1], days[2]})
    rows = sessions.classify(EPOCH, now, remote.history(now), closed)
    assert [(row.state, row.reason) for row in rows] == [
        ("eligible", "committed"), ("outage", "market_closed"), ("outage", "market_closed"),
        ("eligible", "committed"), ("outage", "no_commitment_before_open")]
    assert [row.index for row in rows] == [1, 2, 3, 4, 5]
    assert sessions.accrual(rows).skips == 3
    # The closed day's committed rows decide nothing, so losing them blocks nothing.
    assert sessions.lost_evidence(rows, {days[0]: _hash(days[0]), days[3]: _hash(days[3])}) == ()
    with pytest.raises(sessions.CommitmentError, match="calendar"):
        sessions.classify(EPOCH, now, remote.history(now), frozenset({date(2027, 2, 13)}))


def test_a_closure_cannot_be_added_or_withdrawn_once_the_row_is_recorded(remote):
    days = _days(3)
    remote.run(days[0])
    remote.run(days[1])
    now = sessions.next_open(days[1])
    history, closed = remote.history(now), frozenset({days[1]})
    for day in days[:2]:  # both were recorded as eligible
        with pytest.raises(sessions.CommitmentError, match="recorded"):
            sessions.reconcile(sessions.reconcile((), EPOCH, now, history), EPOCH, now, history,
                               frozenset({day}))
    recorded = sessions.reconcile((), EPOCH, now, history, closed)
    with pytest.raises(sessions.CommitmentError, match="recorded"):
        sessions.reconcile(recorded, EPOCH, now, history)
    later = sessions.next_open(days[2])
    [outage] = sessions.reconcile(recorded, EPOCH, later, remote.history(later), closed)
    with pytest.raises(sessions.CommitmentError, match="recorded"):  # not even an outage
        sessions.reconcile((*recorded, outage), EPOCH, later, remote.history(later),
                           closed | {days[2]})


def test_the_hash_chain_detects_edits_reordering_and_a_wrong_index():
    content = b""
    for day in _days(3):
        content = sessions.append_commitment(
            content, EPOCH, day, trace_sha256=_hash(day), name_count=120, rankable=True,
            completed_at=_at(sessions.nyse.next_session(day), 3))
    lines = content.splitlines(keepends=True)
    for broken in (lines[1] + lines[0] + lines[2], lines[0] + lines[2], lines[1] + lines[2],
                   content.replace(b'"index":2', b'"index":3'), content[:-1],
                   content.replace(b'"name_count":120', b'"name_count":121', 1),
                   content.replace(b'"index":1,', b'"index":1, ', 1)):
        with pytest.raises(sessions.CommitmentError):
            sessions.parse_commitments(broken, EPOCH)
    with pytest.raises(sessions.CommitmentError):  # a session is committed once, in order
        sessions.append_commitment(content, EPOCH, _days(2)[1], trace_sha256=_hash(EPOCH),
                                   name_count=120, rankable=True, completed_at=_at(EPOCH, 23))


def test_recorded_rows_can_never_change(remote):
    days = _days(2)
    for day in days:
        remote.run(day)
    now = sessions.next_open(days[-1])
    rows = sessions.classify(EPOCH, now, remote.history(now))
    altered = (replace(rows[0], state="outage"), rows[1])
    with pytest.raises(sessions.CommitmentError, match="recorded"):
        sessions.reconcile(altered, EPOCH, now, remote.history(now))


def test_lost_or_altered_rows_of_a_committed_session_are_lost_evidence_not_outages(remote):
    days = _days(4)
    remote.run(days[0])
    remote.run(days[1], names=10)
    remote.run(days[2], completed_at=_at(days[3], 13))  # late: its rows decide nothing
    remote.run(days[3])
    now = sessions.next_open(days[-1])
    rows = sessions.classify(EPOCH, now, remote.history(now))
    stored = {days[0]: _hash(days[0]), days[1]: _hash(days[1]), days[3]: _hash(days[3])}
    assert sessions.lost_evidence(rows, stored) == ()
    assert sessions.lost_evidence(rows, {days[3]: "0" * 64}) == (days[0], days[1], days[3])
    assert [row.state for row in rows] == ["eligible", "thin", "outage", "eligible"]


def _rows(pattern: str) -> tuple[sessions.SessionRow, ...]:
    state = {"e": "eligible", "o": "outage", "t": "thin"}
    return tuple(sessions.SessionRow(day, number, state[code], "test", None, None)
                 for number, (day, code) in enumerate(
                     zip(_days(len(pattern)), pattern, strict=True), start=1))


def test_the_29th_skip_before_the_250th_eligible_session_voids():
    at_cap = sessions.accrual(_rows("ot" * 14 + "e" * 250 + "o" * 5))
    assert (len(at_cap.eligible), at_cap.skips, at_cap.void_at) == (250, 28, None)
    over = _rows("ot" * 14 + "e" * 249 + "oe")
    result = sessions.accrual(over)
    assert (len(result.eligible), result.skips) == (250, 29)
    assert result.void_at == over[-2].session


def test_no_function_accepts_a_price_label_or_score():
    banned = ("price", "label", "score", "return", "outcome", "close", "ic")
    public = [item for _, item in inspect.getmembers(sessions, callable)
              if getattr(item, "__module__", None) == sessions.__name__
              and item is not sessions.CommitmentError]
    assert len(public) > 8
    for item in public:
        for name in inspect.signature(item).parameters:
            assert not set(name.lower().split("_")) & {*banned, *(f"{word}s" for word in banned)}
    source = inspect.getsource(sessions)
    assert "import duckdb" not in source and "engine.lib.db" not in source


@pytest.mark.parametrize(("session", "opening"), [
    (date(2027, 3, 12), datetime(2027, 3, 15, 13, 30, tzinfo=UTC)),  # clocks change
    (date(2027, 3, 11), datetime(2027, 3, 12, 14, 30, tzinfo=UTC)),
    (date(2027, 11, 24), datetime(2027, 11, 26, 14, 30, tzinfo=UTC)),  # Thanksgiving
])
def test_the_open_follows_the_exchange_calendar_and_new_york_clock(session, opening):
    assert sessions.next_open(session) == opening
    assert sessions.deadline(session) == opening.replace(hour=12, minute=0)
