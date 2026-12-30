"""An inactive basis review must not turn a provider adjustment into a share split."""
import pytest

from engine import actions
from tests.conftest import SESSIONS, insert_bars

DAYS = SESSIONS
EX = DAYS[36]


def _review(stored, history, factor, *, parent=None, child=None):
    terms = None if parent is None else actions.CapturedShareTerms(
        "PARENT", EX, "issuer notice", parent, child)
    return actions.classify_action_v2("PARENT", EX, factor, dict(zip(DAYS, stored, strict=True)),
                                      dict(zip(DAYS, history, strict=True)), terms=terms)


def test_spinoff_refetch_stamps_do_not_establish_parent_share_units(con):
    # CTVA shape: legacy refetch stamps postdate the distribution; a provider
    # history factor restated old closes but the parent kept one share per share.
    ratio = 6.665
    source = [12. if day < EX else 12.5 for day in DAYS]
    stored = [px * ratio if day < EX else px for day, px in zip(DAYS, source, strict=True)]
    insert_bars(con, "PARENT", DAYS, close=stored)
    con.execute("UPDATE prices SET first_fetched_at=NULL, fetched_at=?", [DAYS[-1]])
    assert actions._adjudicate(con, "PARENT", EX, ratio)["outcome"] == "skipped_already_adjusted"
    report = _review(stored, source, ratio, parent=1., child=("CHILD", .25))
    assert report["economic_action"] == "child_distribution"
    assert report["parent_share_ratio"] == 1.
    assert report["child_entitlement"] == ("CHILD", .25)
    assert report["old_close_dates"] == tuple(DAYS[:36])
    assert report["basis"] == "mixed"
    # Receipts can prove a price basis without proving a legal action.
    unknown = _review(stored, source, ratio)
    assert unknown["economic_action"] == "unconfirmed"
    assert unknown["parent_share_ratio"] is None and unknown["child_entitlement"] is None
    assert unknown["old_close_dates"] == report["old_close_dates"]


def test_older_reverse_split_prefix_is_distinct_from_a_real_offering_gap(con):
    # GRML shape: basis changes far outside the v1 window. The offering gap
    # two sessions after the effective split is genuine in *both* price tapes.
    source = [10. if i < 38 else 5. for i in range(len(DAYS))]
    stored = [.2] * 10 + source[10:]
    insert_bars(con, "PARENT", DAYS, close=stored)
    assert actions._adjudicate(con, "PARENT", EX, .02)["outcome"] == "skipped_sanity"
    report = _review(stored, source, .02, parent=.02)
    assert report["basis"] == "mixed" and report["old_close_dates"] == tuple(DAYS[:10])
    assert report["economic_action"] == "split" and report["parent_share_ratio"] == .02
    assert report["child_entitlement"] is None
    healed = _review(source, source, .02, parent=.02)
    assert healed["basis"] == "aligned" and not healed["old_close_dates"]


def test_stacked_terms_and_noncontiguous_rows_remain_separate():
    old = [0, 2, 5, 8, 35]
    report = _review([40. if i in old else 10. for i in range(len(DAYS))],
                     [10.] * len(DAYS), 4., parent=2., child=("CHILD", .125))
    assert report["old_close_dates"] == tuple(DAYS[i] for i in old)
    assert report["economic_action"] == "split_and_distribution"
    assert report["parent_share_ratio"] == 2. and report["child_entitlement"] == ("CHILD", .125)


@pytest.mark.parametrize("day,bad", [(0, None), (5, float("inf")), (37, 40.), (8, 13.)])
def test_incomplete_conflicted_or_post_ex_old_scale_never_yields_a_partial_review(day, bad):
    source = dict.fromkeys(DAYS, 10.)
    stored = {d: (40. if d < EX else 10.) for d in DAYS}
    if bad is None:
        del source[DAYS[day]]
    else:
        stored[DAYS[day]] = bad
    report = actions.classify_action_v2("PARENT", EX, 4., stored, source)
    assert report["basis"] == "unproven" and report["old_close_dates"] == ()


@pytest.mark.parametrize("shape", ["one_old", "one_post", "near_unity", "null_stored", "nonfinite"])
def test_too_little_scale_evidence_is_unproven(shape):
    factor = 1.01 if shape == "near_unity" else float("nan") if shape == "nonfinite" else 2.
    days = DAYS[:37] if shape == "one_post" else DAYS
    source = dict.fromkeys(days, 10.)
    old = days[:1] if shape == "one_old" else days[:36]
    stored = {day: price * factor if day in old else price for day, price in source.items()}
    if shape == "null_stored":
        stored[EX] = None
    report = actions.classify_action_v2("PARENT", EX, factor, stored, source)
    assert report["basis"] == "unproven" and report["old_close_dates"] == ()


@pytest.mark.parametrize("terms", [
    ("WRONG", EX, "issuer notice", 2., None),
    ("PARENT", DAYS[1], "issuer notice", 2., None),
    ("PARENT", EX, "", 2., None),
    ("PARENT", EX, "issuer notice", float("nan"), None),
    ("PARENT", EX, "issuer notice", True, None),
    ("PARENT", EX, "issuer notice", 1., ("PARENT", .25)),
    ("PARENT", EX, "issuer notice", 1., ("PARENT ", .25)),
    ("PARENT", EX, "issuer notice", 1., ("parent", .25)),
    ("PARENT", EX, "issuer notice", 1., ("CHILD",)),
    ("PARENT", EX, "issuer notice", 1., ("CHILD", True)),
    ("PARENT", EX, "issuer notice", 1., ("CHILD", -1.)),
])
def test_terms_must_match_the_security_date_and_valid_consideration(terms):
    source = dict.fromkeys(DAYS, 10.)
    report = actions.classify_action_v2(
        "PARENT", EX, 2., source, source, terms=actions.CapturedShareTerms(*terms))
    assert report["economic_action"] == "unconfirmed"
    assert report["parent_share_ratio"] is None and report["child_entitlement"] is None
