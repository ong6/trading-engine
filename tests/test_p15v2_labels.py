"""P27 step 3: settled single-basis labels, and one readiness rule for writer and checker.

Every price here is synthetic. EMBJ and SNDK are named only for the shape of the fault they had
under v1 (an entry and an exit on different split bases), never for their real prices.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import duckdb
import pytest

from engine import p15v2_labels as labels
from engine import p15v2_sessions as sessions
from engine import verify_prices
from engine.p15v2_labels import Absence, Decision, Receipt
from server import agent_evaluation

UTC = timezone.utc
SESSION = date(2027, 2, 8)
DAYS = [SESSION]
while len(DAYS) < 40:
    DAYS.append(sessions.nyse.next_session(DAYS[-1]))
WINDOW = DAYS[:9]
ENTRY, EXIT = DAYS[1], DAYS[5]
SETTLED = sessions.session_end(DAYS[8])
FINAL = sessions.session_end(DAYS[25])
DECISION = Decision(SESSION, "EMBJ")


def bar(open_, close, volume=1_000_000):
    return (open_, max(open_, close) * 1.01, min(open_, close) * 0.99, close, volume)


def series(level=20.0, days=WINDOW, step=0.01):
    """Opens at the previous close; closes rise by ``step`` a day."""
    result, close = {}, level
    for day in days:
        result[day] = bar(close, close * (1 + step))
        close *= 1 + step
    return result


def receipt(bars=None, *, store=None, at=SETTLED, splits=(), absence=None, spy=None,
            store_spy=None):
    bars = series() if bars is None else bars
    spy = series(500.0, step=0.001) if spy is None else spy
    return Receipt("EMBJ", "synthetic", sessions.sha256(repr((bars, spy)).encode()), at, bars, spy,
                   bars if store is None else store, spy if store_spy is None else store_spy,
                   tuple(splits), absence)


def scaled(bars, factor, days):
    return {day: (*(value * factor for value in row[:4]), row[4]) if day in days else row
            for day, row in bars.items()}


def without(bars, *days):
    return {day: row for day, row in bars.items() if day not in days}


def state(*receipts, now=None, closures=frozenset()):
    return labels.label_state(DECISION, now or FINAL + timedelta(days=1), receipts, closures)


def test_label_is_next_open_to_fifth_close_net_of_cost_against_spy():
    result = state(receipt(), now=SETTLED)
    label = result.label
    assert (result.state, label.kind) == ("terminal", "complete")
    assert (label.entry_date, label.exit_date) == (ENTRY, EXIT)
    name = label.exit_close * 0.999 / (label.entry_open * 1.001) - 1
    spy = label.spy_exit_close * 0.999 / (label.spy_entry_open * 1.001) - 1
    assert label.net_excess_return == pytest.approx(name - spy)
    assert label.exit_close / label.entry_open == pytest.approx(1.01 ** 5)


def test_nothing_is_written_before_the_third_session_after_the_exit():
    early = receipt(at=SETTLED - timedelta(seconds=1))
    assert state(receipt(), now=SETTLED - timedelta(seconds=1)).state == "pending"
    # A response fetched before settlement can never become the label, however long we wait.
    assert state(early, now=SETTLED + timedelta(days=1)).state == "pending"
    assert state(early).state == "unresolved"


def _v1_store(bars, spy, fetched):
    con = duckdb.connect()
    con.execute("CREATE TABLE prices (ticker VARCHAR,date DATE,open DOUBLE,high DOUBLE,"
                "low DOUBLE,close DOUBLE,volume BIGINT,fetched_at TIMESTAMP)")
    con.executemany("INSERT INTO prices VALUES (?,?,?,?,?,?,?,?)", [
        (ticker, day, *row, fetched(day)) for ticker, rows in (("EMBJ", bars), ("SPY", spy))
        for day, row in rows.items()])
    return con


def test_embj_case_v1_labels_across_split_bases_and_v2_holds_until_one_basis():
    """The provider records a 4:1 split but has not adjusted the bars before it."""
    adjusted = series()
    raw = scaled(adjusted, 4.0, DAYS[:3])
    con = _v1_store(raw, series(500.0, step=0.001), lambda day: datetime(2027, 3, 1))
    wrong = agent_evaluation._label_outcome(con, "EMBJ", DAYS[1:6], FINAL)
    assert wrong["asset_return"] < -0.7  # the v1 defect: a 4:1 split read as a loss
    split = [("EMBJ", DAYS[3], 4.0)]
    unadjusted = receipt(raw, splits=split)
    held = state(unadjusted, now=SETTLED)
    assert (held.state, held.reason) == ("pending", "split_not_on_one_basis")
    later = receipt(adjusted, splits=split, at=SETTLED + timedelta(days=5))
    fixed = state(unadjusted, later)
    assert fixed.state == "terminal"
    assert fixed.label.exit_close / fixed.label.entry_open == pytest.approx(1.01 ** 5)


def test_sndk_case_a_store_entry_on_the_old_basis_holds_the_label():
    """The provider's response is on one basis; the store still has the entry on the old one."""
    adjusted = series()
    split = [("EMBJ", DAYS[3], 10.0)]
    mixed = receipt(adjusted, store=scaled(adjusted, 10.0, [ENTRY]), splits=split)
    assert state(mixed, now=SETTLED).reason == "store_disagrees"
    repaired = receipt(adjusted, splits=split, at=SETTLED + timedelta(days=2))
    assert state(mixed, repaired).state == "terminal"


@pytest.mark.parametrize("ratio", [4.0, 1.5, 0.1])
def test_split_continuity_is_judged_at_the_recorded_ratio(ratio):
    crash = series()
    crash = scaled(crash, 0.85, DAYS[3:])  # a real 15% fall on the ex-date stays a label
    split = [("EMBJ", DAYS[3], ratio)]
    assert state(receipt(crash, splits=split)).state == "terminal"
    raw = scaled(series(), ratio, DAYS[:3])
    assert state(receipt(raw, splits=split)).reason == "split_not_on_one_basis"
    # Only part of the history adjusted: continuous on the ex-date, broken a day earlier.
    partial = scaled(series(), ratio, DAYS[:2])
    assert state(receipt(partial, splits=split)).reason == "split_not_on_one_basis"


def test_a_split_outside_the_window_or_on_spy_is_handled():
    assert state(receipt(splits=[("EMBJ", SESSION, 4.0)])).state == "terminal"
    spy = scaled(series(500.0, step=0.001), 2.0, DAYS[:3])
    assert state(receipt(spy=spy, splits=[("SPY", DAYS[3], 2.0)])).reason == (
        "split_not_on_one_basis")
    assert state(receipt(splits=[("OTHER", DAYS[3], 4.0)])).reason == "unreadable_split"
    assert state(receipt(splits=[("EMBJ", DAYS[3], 0.0)])).reason == "unreadable_split"


def test_provisional_open_v1_keeps_it_and_v2_uses_the_settled_one():
    settled = series()
    provisional = settled | {ENTRY: bar(settled[ENTRY][0] * 1.03, settled[ENTRY][3])}
    con = _v1_store({day: provisional[day] for day in DAYS[:6]},
                    series(500.0, step=0.001, days=DAYS[:6]),
                    lambda day: datetime(day.year, day.month, day.day, 22))
    v1 = agent_evaluation._label_outcome_when_ready(
        con, "EMBJ", DAYS[1:6], sessions.session_end(EXIT) + timedelta(hours=8))
    assert v1["entry_open"] == provisional[ENTRY][0]  # written the night of the exit
    assert state(receipt(provisional, at=sessions.session_end(EXIT) + timedelta(hours=8)),
                 receipt(settled)).label.entry_open == settled[ENTRY][0]
    # An open outside its own range is never used, settled or not.
    low = settled[ENTRY]
    broken = settled | {ENTRY: (low[0] * 0.5, *low[1:])}
    assert state(receipt(broken)).reason == "invalid_bar"


def test_store_tolerance_is_the_price_verifiers():
    assert labels.TOLERANCE_BP == verify_prices.TOLERANCE_BP
    assert labels.TOLERANCE_ABS_USD == verify_prices.TOLERANCE_ABS_USD
    for left, right in ((100.0, 100.1), (100.0, 100.11), (1.0, 1.0099), (1.0, 1.011),
                        (50.0, 50.0), (250.0, 249.7)):
        assert labels.within_tolerance(left, right) == verify_prices._within_tolerance(
            left, right, verify_prices.TOLERANCE_BP, verify_prices.TOLERANCE_ABS_USD)


def test_store_must_agree_on_every_value_used():
    bars, spy = series(), series(500.0, step=0.001)
    for changed in ({"store": scaled(bars, 1.002, [EXIT])}, {"store": without(bars, ENTRY)},
                    {"store_spy": scaled(spy, 1.002, [ENTRY])}, {"store_spy": without(spy, EXIT)}):
        assert state(receipt(**changed)).reason == "store_disagrees"
    assert state(receipt(store=scaled(bars, 1.0009, [ENTRY, EXIT]))).state == "terminal"


def test_halt_confirmed_by_resumption_exits_at_the_last_available_close():
    halted = without(series(), *DAYS[4:7])
    label = state(receipt(halted)).label
    assert (label.kind, label.exit_date) == ("last_available_close", DAYS[3])
    assert label.exit_close == halted[DAYS[3]][3]
    assert label.spy_exit_close == series(500.0, step=0.001)[DAYS[3]][3]
    no_trade = series() | {day: bar(20.0, 20.0, volume=0) for day in DAYS[4:7]}
    assert state(receipt(no_trade)).label.exit_date == DAYS[3]


def test_silence_alone_never_confirms_a_halt_or_a_delisting():
    gone = without(series(), *DAYS[4:9])
    assert state(receipt(gone), now=SETTLED).reason == "absence_not_confirmed"
    assert state(receipt(gone)).state == "unresolved"
    delisted = Absence("delisted", DAYS[4], "synthetic exchange directory")
    assert state(receipt(gone, absence=delisted)).label.kind == "last_available_close"
    halted = Absence("halted", DAYS[4], "synthetic halt notice")
    assert state(receipt(gone, absence=halted)).state == "terminal"
    # A directory drop dated before the last trade, or a later "halt", does not explain the gap.
    for bad in (Absence("delisted", DAYS[2], "x"), Absence("halted", DAYS[6], "x"),
                Absence("missing", DAYS[4], "x"), Absence("halted", DAYS[4], "")):
        assert state(receipt(gone, absence=bad)).reason == "absence_not_confirmed"
    # The store traded on a day the provider says is missing.
    assert state(receipt(gone, store=series(), absence=delisted)).reason == "store_disagrees"


def test_a_name_that_never_opens_scores_zero_excess_as_in_v1():
    label = state(receipt(without(series(), *DAYS[1:4]))).label
    assert (label.kind, label.entry_date, label.exit_date) == ("missing_entry", SESSION, SESSION)
    assert label.net_excess_return == 0.0
    assert state(receipt(without(series(), SESSION))).reason == "incomplete_window"


def test_spy_or_calendar_gaps_hold_and_a_declared_closure_moves_the_window():
    spy = series(500.0, step=0.001)
    assert state(receipt(spy=without(spy, DAYS[7]))).reason == "spy_incomplete"
    weekend = series() | {date(2027, 2, 13): bar(20.0, 20.0)}
    assert state(receipt(weekend)).reason == "off_calendar_bar"
    closed = frozenset({DAYS[2]})
    days = [day for day in DAYS[:10] if day not in closed]
    moved = receipt(series(days=days), spy=series(500.0, days=days, step=0.001),
                    at=sessions.session_end(DAYS[9]))
    assert state(moved, closures=closed).label.exit_date == DAYS[6]
    traded = receipt(series(days=days), spy=series(500.0, days=DAYS[:10], step=0.001),
                     at=sessions.session_end(DAYS[9]))
    refused = state(traded, now=FINAL + timedelta(days=4), closures=closed)  # SPY has a bar
    assert (refused.state, refused.reason) == ("unresolved", "off_calendar_bar")
    with pytest.raises(ValueError):
        state(receipt(), closures=frozenset({date(2027, 2, 13)}))


def test_unresolved_is_final_twenty_sessions_after_the_exit():
    held = receipt(store={})
    assert state(held, now=FINAL).state == "pending"
    assert state(held, now=FINAL + timedelta(seconds=1)).state == "unresolved"
    late = receipt(at=FINAL + timedelta(hours=1))
    assert state(held, late).state == "unresolved"  # a later repair cannot rescue it
    assert state(held, receipt(at=FINAL)).state == "terminal"
    assert state().reason == "no_settled_receipt"


def test_the_first_valid_receipt_is_the_label_and_later_ones_are_only_reported():
    first = receipt()
    second = receipt(scaled(series(), 1.05, [EXIT]), at=SETTLED + timedelta(days=1))
    result = state(second, first)
    assert result.label.receipt_sha256 == labels.receipt_sha256(first)
    [revision] = labels.revisions(DECISION, result, (first, second))
    assert revision.receipt_sha256 == labels.receipt_sha256(second)
    assert revision.net_excess_return > result.label.net_excess_return
    assert labels.revisions(DECISION, result, (first,)) == ()


def test_writer_and_checker_agree_at_every_moment():
    """v1's event check called a label missing at five sessions while its writer waited for eight."""
    cases = {
        Decision(SESSION, "EMBJ"): (receipt(),),
        Decision(SESSION, "HELD"): (replace(receipt(store={}), ticker="HELD"),),
        Decision(DAYS[1], "NONE"): (),
    }
    recorded = {}
    for day in DAYS[4:32]:
        for now in (sessions.session_end(day), sessions.session_end(day) + timedelta(hours=1)):
            due = labels.write_labels(recorded, cases, now, cases)
            assert (len(labels.check_labels(recorded, cases, now, cases)) == len(due))
            recorded |= due
            assert labels.check_labels(recorded, cases, now, cases) == ()
            assert labels.write_labels(recorded, cases, now, cases) == {}
    assert [item.state for item in recorded.values()] == ["terminal", "unresolved", "unresolved"]
    altered = {**recorded, DECISION: replace(recorded[DECISION], reason="edited")}
    assert labels.check_labels(altered, [DECISION], FINAL, cases) == ((DECISION, "differs"),)
    early = {DECISION: recorded[DECISION]}
    assert labels.check_labels(early, cases, sessions.session_end(EXIT), cases) == (
        (DECISION, "written_too_early"),)
    with pytest.raises(ValueError):
        labels.label_state(Decision(SESSION, "OTHER"), FINAL, (receipt(),))
