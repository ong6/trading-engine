"""P27 step 4: the statistic, its looks, and a synthetic null run through all three steps."""
from __future__ import annotations

import itertools
import json
from datetime import date, timedelta

import numpy as np
import pytest

from engine import p15v2_labels as labels
from engine import p15v2_sessions as sessions
from engine import p15v2_statistic as statistic
from engine.p15v2_labels import Decision, LabelState
from farm.stats import p15_v2_power as power

EPOCH = date(2027, 2, 8)
D = next(design for design in power.DESIGNS if design.name.startswith("D: "))
BEFORE_A_LOOK = {"status", "reason", "eligible_sessions", "skipped_sessions", "labelled_sessions",
                 "pairs", "unresolved_pairs", "lost_sessions", "stop_look", "final_look",
                 "difference_sd"}


def _rows(rng, names=80, **changes):
    return [{"ticker": f"N{i:03d}", "champion_score": float(rng.normal()), "rule_rank": rank + 1,
             "beta60": float(rng.normal(1, 0.4)), "vol60": float(np.exp(rng.normal(-4, 0.4))),
             "held": False, **changes} for i, rank in enumerate(rng.permutation(names).tolist())]


# --- one session ------------------------------------------------------------------------------

def test_session_value_matches_the_power_scripts_functions():
    rng = np.random.default_rng(1)
    for _ in range(20):
        rows = _rows(rng, 120)
        excess = {row["ticker"]: float(value) for row, value in zip(
            rows, rng.standard_t(3, 120) * 0.05, strict=True)}
        column = {name: np.array([row[name] for row in rows], dtype=float) for name in
                  ("champion_score", "rule_rank", "beta60", "vol60")}
        residual = power.neutral(np.array(list(excess.values())), column["beta60"],
                                 np.log(column["vol60"]))
        champion = power.rank_ic(column["champion_score"], residual)
        value = statistic.session_value(rows, excess)
        assert value.champion_ic == pytest.approx(champion)
        assert value.difference == pytest.approx(
            champion - power.rank_ic(-column["rule_rank"], residual))


def test_missing_outcomes_take_the_exact_worst_ranks():
    rng = np.random.default_rng(2)
    beaten = 0
    for _ in range(150):
        weight = rng.normal(size=6)
        weight -= weight.mean()
        outcome = rng.integers(0, 4, 6).astype(float)
        missing = rng.choice(6, size=int(rng.integers(1, 4)), replace=False)
        outcome[missing] = np.nan
        known = np.flatnonzero(np.isfinite(outcome))
        candidates = []
        for spots in itertools.product(np.arange(-0.5, 4), repeat=len(missing)):
            for tie in itertools.permutations(range(len(missing))):
                filled = outcome.copy()
                filled[missing] = np.array(spots) + np.array(tie) * 0.01
                candidates.append(weight @ power.ranks(filled))
        ranks = statistic.worst_ranks(outcome, weight)
        assert weight @ ranks == pytest.approx(min(candidates))
        assert (np.argsort(np.argsort(outcome[known], kind="stable")).shape == known.shape)
        assert sorted(ranks[missing]) == sorted(set(ranks[missing]))
        extreme = outcome.copy()
        extreme[missing] = np.where(weight[missing] > 0, -9 - weight[missing], 9 - weight[missing])
        beaten += weight @ ranks < weight @ power.ranks(extreme) - 1e-9
    assert beaten > 0  # top-or-bottom is sometimes kinder to the champion than the true worst


def test_no_value_of_a_missing_label_is_worse_than_leaving_it_unresolved():
    rng = np.random.default_rng(3)
    rows = _rows(rng, beta60=1.0, vol60=0.02)  # flat exposures: only the ranks can move
    excess = {row["ticker"]: float(value) for row, value in zip(
        rows, rng.normal(0, 0.05, 80), strict=True)}
    for name in excess:
        worst = statistic.session_value(rows, excess | {name: None})
        assert worst.unresolved == 1
        tried = [statistic.session_value(rows, excess | {name: float(guess)})
                 for guess in np.linspace(-0.2, 0.2, 21)]
        assert worst.difference <= min(value.difference for value in tried) + 1e-12
        assert worst.champion_ic <= min(value.champion_ic for value in tried) + 1e-12


def test_held_and_invalid_names_are_left_out_and_duplicates_refused():
    rows = _rows(np.random.default_rng(4), 6)
    rows[0]["held"] = True
    rows[1]["champion_score"] = None
    rows[2]["vol60"] = 0.0
    assert [row["ticker"] for row in statistic.primary_rows(rows)] == ["N003", "N004", "N005"]
    with pytest.raises(statistic.StatisticError):
        statistic.primary_rows(rows + rows[-1:])
    with pytest.raises(statistic.StatisticError):
        statistic.session_value(_rows(np.random.default_rng(4), champion_score=1.0),
                                {f"N{i:03d}": float(i) for i in range(80)})


# --- looks against the power script -----------------------------------------------------------

@pytest.mark.parametrize("effect", [0.0, 0.03, 0.05])
def test_both_looks_agree_with_the_power_script_on_every_seeded_draw(effect):
    draws = power.noise(np.random.default_rng(20261222), 3000, 250, D.sd, D.acf)
    expected = power.passes(D, draws, effect)[:, 0]
    actual = []
    for draw in draws + effect:
        verdict = statistic.final_look(draw, np.ones(250))
        assert verdict["blocks"] == 25
        actual.append(not statistic.stop_look(draw[:120]) and verdict["passed"])
    assert actual == expected.tolist()
    rate = float(np.mean(actual))
    assert rate < 0.05 if effect == 0 else rate > 0.45


def test_looks_need_their_exact_size_and_a_positive_champion():
    values = np.random.default_rng(5).normal(0.2, 0.05, 250)
    assert statistic.final_look(values, np.full(250, 0.01))["passed"]
    assert not statistic.final_look(values, np.zeros(250))["passed"]
    assert not statistic.final_look(np.full(250, 0.5), np.ones(250))["passed"]  # no spread
    assert statistic.stop_look(np.zeros(120))
    for size in (119, 121):
        with pytest.raises(statistic.StatisticError):
            statistic.stop_look(np.ones(size))
    for size in (249, 251):
        with pytest.raises(statistic.StatisticError):
            statistic.final_look(np.ones(size), np.ones(size))


# --- evaluate ---------------------------------------------------------------------------------

def _terminal(value: float) -> LabelState:
    return LabelState("terminal", "settled", labels.Label(
        "complete", EPOCH, EPOCH, 1.0, 1.0, 1.0, 1.0, value, "0" * 64))


def _case(pattern: str, *, edge=0.0, seed=6, names=80):
    """Session rows for a pattern of e, o and t, with decisions and labels for each ``e``."""
    rng, rows, decisions, outcome, day = np.random.default_rng(seed), [], {}, {}, EPOCH
    for index, code in enumerate(pattern, start=1):
        trace = count = None
        if code != "o":
            held = _rows(rng, names if code == "e" else 20)
            decisions[day] = held
            trace, count = statistic.decisions_sha256(held), len(held)
            for item in held if code == "e" else ():
                outcome[Decision(day, item["ticker"])] = _terminal(
                    float(edge * item["champion_score"] + rng.normal()))
        state = {"e": "eligible", "o": "outage", "t": "thin"}[code]
        rows.append(sessions.SessionRow(day, index, state, "test", trace, count))
        day = sessions.nyse.next_session(day)
    return rows, decisions, outcome


@pytest.fixture(scope="module")
def winning():
    return _case("e" * 250 + "e", edge=0.3)


def test_before_each_look_only_counts_and_spread_are_returned(winning):
    rows, decisions, outcome = winning
    early = statistic.evaluate(rows[:119], decisions, outcome)
    assert (set(early), early["status"]) == (BEFORE_A_LOOK, "collecting")
    assert early["stop_look"] is early["final_look"] is None
    # Swapping champion and rule negates every difference; the report must not change at all.
    swapped = {day: [item | {"champion_score": -item["rule_rank"],
                             "rule_rank": -item["champion_score"]} for item in items]
               for day, items in decisions.items()}
    mirrored = [sessions.SessionRow(row.session, row.index, row.state, row.reason,
                                    statistic.decisions_sha256(swapped[row.session]),
                                    row.name_count) for row in rows]
    assert statistic.evaluate(mirrored[:119], swapped, outcome) == early
    assert statistic.evaluate(mirrored[:120], swapped, outcome)["status"] == "kill"
    middle = statistic.evaluate(rows[:249], decisions, outcome)
    assert (set(middle), middle["status"]) == (BEFORE_A_LOOK, "collecting")
    assert set(middle["stop_look"]) == {"sessions", "through", "inputs_sha256", "decision"}
    assert (middle["stop_look"]["decision"], middle["final_look"]) == ("continue", None)


def test_the_final_look_uses_the_first_250_however_late_it_runs(winning):
    rows, decisions, outcome = winning
    exact = statistic.evaluate(rows[:250], decisions, outcome)
    late = statistic.evaluate(rows, decisions, outcome)
    assert exact == late
    assert (exact["status"], exact["final_look"]["sessions"]) == ("pass", 250)
    json.dumps(exact)


def test_a_look_waits_for_labels_and_is_blocked_by_lost_rows(winning):
    rows, decisions, outcome = winning
    pending = outcome | {Decision(rows[119].session, "N000"): LabelState("pending", "x")}
    assert statistic.evaluate(rows[:120], decisions, pending)["status"] == "awaiting_labels"
    lost = {day: item for day, item in decisions.items() if day != rows[3].session}
    report = statistic.evaluate(rows[:120], lost, outcome)
    assert (report["status"], report["stop_look"]) == ("blocked", None)
    assert report["lost_sessions"] == [rows[3].session.isoformat()]
    changed = [dict(item) for item in decisions[rows[3].session]]
    changed[0]["champion_score"] += 1e-9
    assert statistic.evaluate(rows[:120], decisions | {rows[3].session: changed},
                              outcome)["status"] == "blocked"
    later = {day: item for day, item in decisions.items() if day != rows[130].session}
    after = statistic.evaluate(rows, later, outcome)
    assert (after["status"], after["stop_look"]["decision"]) == ("blocked", "continue")


def test_more_than_one_percent_unresolved_pairs_voids_and_exactly_one_does_not():
    rows, decisions, outcome = _case("e" * 120, edge=0.3)
    allowed = 96  # 1% of 120 sessions x 80 names
    gone = [Decision(row.session, "N000") for row in rows][:allowed]
    outcome |= {item: LabelState("unresolved", "x") for item in gone}
    report = statistic.evaluate(rows, decisions, outcome)
    assert (report["status"], report["unresolved_pairs"]) == ("collecting", allowed)
    outcome[Decision(rows[0].session, "N001")] = LabelState("unresolved", "x")
    report = statistic.evaluate(rows, decisions, outcome)
    assert (report["status"], report["reason"]) == ("void", "unresolved_labels")
    assert report["stop_look"] is None


def test_the_outage_cap_voids_only_looks_that_end_after_it():
    rows, decisions, outcome = _case("ot" * 14 + "e" * 119 + "oe", edge=0.3)
    report = statistic.evaluate(rows, decisions, outcome)
    assert (report["status"], report["reason"], report["stop_look"]) == ("void", "outage_cap", None)
    rows, decisions, outcome = _case("ot" * 14 + "e" * 120 + "o", edge=-0.3)
    pending = {Decision(rows[28].session, "N000"): LabelState("pending", "x")}
    assert statistic.evaluate(rows, decisions, outcome | pending)["status"] == "awaiting_labels"
    assert statistic.evaluate(rows, decisions, outcome)["status"] == "kill"
    rows, decisions, outcome = _case("ot" * 14 + "e" * 120 + "o", edge=0.3)
    report = statistic.evaluate(rows, decisions, outcome)
    assert (report["status"], report["stop_look"]["decision"]) == ("void", "continue")


# --- synthetic null, end to end ---------------------------------------------------------------

NAMES, SKIPPED = 120, {7: "outage", 30: "thin", 31: "outage", 140: "outage"}


def _world(scored, closed=()):
    """Random walks with market exposure; the scores know nothing about them."""
    rng = np.random.default_rng(27)
    days = [EPOCH]
    while len(days) < scored + 27:
        days.append(sessions.nyse.next_session(days[-1]))
    beta, vol = rng.normal(1, 0.4, NAMES), np.exp(rng.normal(-3.8, 0.4, NAMES))
    market = rng.normal(0, 0.01, len(days))
    moves = beta * market[:, None] + vol * rng.standard_normal((len(days), NAMES))
    close = 50 * np.exp(np.cumsum(moves, axis=0))
    spy_close = 500 * np.exp(np.cumsum(market))

    def bars(path):
        path = path.tolist()
        opens = [path[0], *path[:-1]]
        return {day: (left, max(left, right) * 1.01, min(left, right) * 0.99, right, 1_000_000)
                for day, left, right in zip(days, opens, path, strict=True) if day not in closed}

    return days, beta, vol, {f"N{i:03d}": bars(close[:, i]) for i in range(NAMES)}, bars(spy_close)


@pytest.fixture(scope="module")
def null_world():
    world = days, _, _, book, _ = _world(254)
    for day in days[60:63]:  # a halt that ends
        del book["N000"][day]
    for day in days[200:]:  # silence nobody explains
        del book["N001"][day]
    return world


def _run(world, seed, scored=254, skipped=SKIPPED, closures=frozenset()):
    """Commit, reconcile and label every session, at the end of the sample.

    Scoring also runs on a closed day: it cannot know, and it commits on time.
    """
    days, beta, vol, book, spy = world
    rng, now = np.random.default_rng(seed), sessions.session_end(days[-1]) + timedelta(hours=1)
    content, decisions, before = b"", {}, "commit-0"
    receipts = [sessions.RemoteReceipt(None, before, sessions.session_end(EPOCH), b"")]
    for i, day in enumerate(days[:scored]):
        if skipped.get(i) == "outage":
            continue
        listed = [j for j in range(NAMES) if day in book[f"N{j:03d}"] or day not in spy]
        rule = rng.permutation(len(listed)).tolist()
        decisions[day] = [
            {"ticker": f"N{j:03d}", "champion_score": float(rng.normal()), "rule_rank": rank + 1,
             "beta60": float(beta[j]), "vol60": float(vol[j]), "held": False}
            for j, rank in zip(listed, rule, strict=True)][: 60 if i in skipped else None]
        completed = sessions.next_open(day) - timedelta(hours=8)
        content = sessions.append_commitment(
            content, EPOCH, day, trace_sha256=statistic.decisions_sha256(decisions[day]),
            name_count=len(decisions[day]), rankable=True, completed_at=completed)
        receipts.append(sessions.RemoteReceipt(
            before, f"commit-{i + 1}", completed + timedelta(minutes=2), content))
        before = f"commit-{i + 1}"
    rows = sessions.reconcile((), EPOCH, now, sessions.RemoteHistory(tuple(receipts), before, now),
                              closures)
    traded = [day for day in days if day in spy]
    evidence = {}
    for day, items in decisions.items():
        window = [day, *[item for item in traded if item > day][:8]]
        benchmark = {item: spy[item] for item in window if item in spy}
        for item in items:
            own = book[item["ticker"]]
            own = {day_: own[day_] for day_ in window if day_ in own}
            evidence[Decision(day, item["ticker"])] = [labels.Receipt(
                item["ticker"], "synthetic", "0" * 64, sessions.session_end(window[-1]), own,
                benchmark, own, benchmark)]
    recorded = labels.write_labels({}, evidence, now, evidence, closures)
    return rows, decisions, recorded, evidence, now


@pytest.mark.slow
def test_a_null_run_through_sessions_labels_and_statistic(null_world):
    days, beta, vol, book, spy = null_world
    rows, decisions, recorded, evidence, now = _run(null_world, 1)
    assert [rows[i].state for i in sorted(SKIPPED)] == list(SKIPPED.values())
    assert labels.check_labels(recorded, list(evidence)[:2000], now, evidence) == ()
    kinds = {state.label.kind if state.label else state.state for state in recorded.values()}
    assert kinds == {"complete", "last_available_close", "missing_entry", "unresolved"}
    report = statistic.evaluate(rows, decisions, recorded)
    assert (report["eligible_sessions"], report["skipped_sessions"]) == (250, 4)
    assert 0 < report["unresolved_pairs"] < 10

    # Rebuild the series from the raw bars with the power script's own functions.
    differences = {}
    for i, day in enumerate(days[:254]):
        names = [item["ticker"] for item in decisions.get(day, ())]
        window = days[i + 1: i + 6]
        if i in SKIPPED or not all(set(window) <= set(book[name]) for name in names):
            continue
        numbers = [int(name[1:]) for name in names]
        cost = 0.999 / 1.001
        outcome = np.array([cost * (book[name][window[-1]][3] / book[name][window[0]][0]
                                    - spy[window[-1]][3] / spy[window[0]][0]) for name in names])
        residual = power.neutral(outcome, beta[numbers], np.log(vol[numbers]))
        left, right = (np.array([item[key] for item in decisions[day]], dtype=float)
                       for key in ("champion_score", "rule_rank"))
        differences[day] = power.rank_ic(left, residual) - power.rank_ic(-right, residual)
    assert len(differences) > 235
    for day, expected in differences.items():
        excess = {item["ticker"]: recorded[Decision(day, item["ticker"])].label.net_excess_return
                  for item in decisions[day]}
        assert statistic.session_value(decisions[day], excess).difference == pytest.approx(expected)
    assert report["status"] == "kill"


def test_a_market_closure_in_the_middle_costs_one_skip_and_no_labels():
    closed = _world(0)[0][5]
    world = days, _, _, book, _ = _world(12, closed={closed})
    rows, decisions, recorded, evidence, now = _run(world, 2, 12, {}, frozenset({closed}))
    assert [(row.state, row.reason) for row in rows[4:7]] == [
        ("eligible", "committed"), ("outage", "market_closed"), ("eligible", "committed")]
    rows = rows[:12]  # nothing was scored after these
    before = recorded[Decision(days[4], "N000")].label
    assert (before.entry_date, before.exit_date) == (days[6], days[10])
    assert before.entry_open == book["N000"][days[6]][0]
    lost = {day: item for day, item in decisions.items() if day != closed}
    report = statistic.evaluate(rows, lost, recorded)
    assert (report["eligible_sessions"], report["labelled_sessions"]) == (11, 11)
    assert (report["skipped_sessions"], report["unresolved_pairs"]) == (1, 0)
    assert (report["status"], report["lost_sessions"]) == ("collecting", [])
    # The closed day itself has no entry of its own to measure: it could only be unresolved.
    assert recorded[Decision(closed, "N000")].state == "unresolved"


@pytest.mark.slow
def test_persistent_random_scores_rarely_pass_on_overlapping_labels():
    """Champion and rule are both redrawn for each pair: pairs that share one rule share its luck."""
    rng, passed = np.random.default_rng(8), 0
    for _ in range(3):
        beta, vol = rng.normal(1, 0.4, 80), np.exp(rng.normal(-3.8, 0.4, 80))
        market = rng.normal(0, 0.01, 256)
        price = np.exp(np.cumsum(beta * market[:, None] + vol * rng.standard_normal((256, 80)), 0))
        excess = price[5:255] / price[:250] - np.exp(np.cumsum(market))[5:255, None]
        for _ in range(20):
            scores, values = rng.standard_normal((2, 80)), []
            for day in range(250):
                scores = 0.98 * scores + np.sqrt(1 - 0.98 ** 2) * rng.standard_normal((2, 80))
                rows = [{"ticker": f"N{i:03d}", "champion_score": left, "rule_rank": right,
                         "beta60": one, "vol60": two, "held": False} for i, (left, right, one, two)
                        in enumerate(zip(*scores.tolist(), beta.tolist(), vol.tolist(), strict=True))]
                values.append(statistic.session_value(rows, {
                    f"N{i:03d}": value for i, value in enumerate(excess[day].tolist())}))
            passed += not statistic.stop_look([value.difference for value in values[:120]]) and (
                statistic.final_look([value.difference for value in values],
                                     [value.champion_ic for value in values])["passed"])
    assert passed <= 8  # 3.9% expected of 60; see plan P27
