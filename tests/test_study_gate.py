"""P28: the research gate's false-pass rate and power, and the checks that feed it.

The null and the planted edge are tested separately. Every simulation is seeded.
"""
import inspect
import json
import math
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

from farm.study.benchmark import Benchmark, match_cells, money_excess, skill_excess
from farm.study.costs import CostSelection, calculate
from farm.study.data import Bar, Dividend, MarketData, PriceSource
from farm.study.gate import (
    CLEAN_YEARS,
    CLEAN_Z,
    MIN_POWER,
    NW_LAG,
    Registration,
    clean_decisions,
    clean_test,
    gate_power,
    gate_t,
    history_screen,
    larger_se,
    register,
    simulate_gate,
)
from farm.study.gate_paths import simulate_paths
from farm.study.protocol import HoldoutAlreadyOpened, RunIdentity, open_clean_look
from farm.study.simulate import simulate_portfolio
from farm.study.spec import FillPoint, PortfolioStrategy
from farm.study.stats import volatility_neutral_spread
from farm.study.universe import ListingInterval, Universe
from farm.walkforward.monthly import newey_west_t
from farm.walkforward.protocol import Fold
from sim.costs import charge

FALSE_PASS_CAP = 0.0125
# P28 with the statistic adopted on 2026-12-23, from one million families.
PLAN_POWER = {0.8: 0.185, 1.2: 0.495, 2.0: 0.948}
ARTEFACT_SHARE = 0.30
COSTS = CostSelection("ibkr_size_v1", ("ibkr_size_harsh_v1",))


# The rule: false passes, then power.

def test_dead_families_pass_at_most_the_cap():
    mixed = simulate_gate(0.0, families=20_000, seed=1, artefact_share=ARTEFACT_SHARE)
    assert mixed["gate"] + 2 * mixed["gate_se"] <= FALSE_PASS_CAP
    # "At most 1.25% each": the cap must hold for the worst family, whose history always lies.
    contaminated = simulate_gate(0.0, families=400_000, seed=2, artefact_share=1.0)
    assert contaminated["history"] > 0.97
    assert contaminated["gate"] <= FALSE_PASS_CAP
    clean = simulate_gate(0.0, families=200_000, seed=3)
    assert clean["gate"] < 0.002


def test_clean_boundary_size_by_numerical_integration():
    """An independent method: carry the density of the unfinished paths from look to look."""
    grid = np.linspace(-1, 8, 3_601)
    step = grid[1] - grid[0]
    density, passed, before = None, 0.0, 0.0
    for years, bar in zip(CLEAN_YEARS, CLEAN_Z, strict=True):
        gap = years - before
        if density is None:
            density = np.exp(-grid ** 2 / (2 * gap)) / math.sqrt(2 * math.pi * gap)
        else:
            reach = math.ceil(8 * math.sqrt(gap) / step)
            offsets = np.arange(-reach, reach + 1) * step
            kernel = np.exp(-offsets ** 2 / (2 * gap)) / math.sqrt(2 * math.pi * gap)
            density = np.convolve(density, kernel)[reach:reach + len(grid)] * step
        upper = bar * math.sqrt(years)
        passed += density[grid >= upper].sum() * step
        density = np.where((grid >= 0) & (grid < upper), density, 0.0)
        before = years
    assert passed <= FALSE_PASS_CAP
    families, years = 400_000, np.asarray(CLEAN_YEARS)
    steps = np.sqrt(np.diff(np.r_[0.0, years]))
    z = (steps * np.random.default_rng(4).standard_normal((families, 5))).cumsum(1) / np.sqrt(years)
    se = math.sqrt(passed * (1 - passed) / families)
    assert (clean_decisions(z) > 0).mean() == pytest.approx(passed, abs=4 * se)
    # With an estimated standard error that is never below the iid one, the gate passes fewer.
    assert simulate_gate(0.0, families=families, seed=4)["clean"] < passed


@pytest.mark.parametrize("true_ir", sorted(PLAN_POWER))
def test_power_matches_the_plan(true_ir):
    result = simulate_gate(true_ir, families=200_000, seed=int(true_ir * 10),
                           artefact_share=ARTEFACT_SHARE)
    assert result["gate"] == pytest.approx(PLAN_POWER[true_ir], abs=0.005)


@pytest.mark.slow
def test_daily_paths_agree_with_the_yearly_simulation_and_correlation_hurts():
    """Two simulations of one gate: whole daily paths, and yearly means with separate errors."""
    def rates(rho):
        rows = simulate_paths(rho, families=2_000, cells=((0.0, 1.0), (1.2, 0.0)))
        return {(row["ir"], row["statistic"]): row for row in rows}

    independent = rates(0.0)
    daily, yearly = independent[1.2, "gate"], simulate_gate(1.2, families=200_000, seed=7)
    assert abs(daily["rate"] - yearly["gate"]) < 4 * daily["se"]
    correlated = rates(0.2)
    # Always-false history: the adopted statistic removes much of the excess, not all of it (P28).
    assert correlated[0.0, "gate"]["rate"] < correlated[0.0, "iid"]["rate"]
    assert correlated[1.2, "gate"]["rate"] < daily["rate"]


# The statistic: the larger of two variances, with a lag no study can choose.

def _ar1(rho, count=2_000):
    noise = np.random.default_rng(8).standard_normal(count)
    for day in range(1, count):
        noise[day] += rho * noise[day - 1]
    return noise + 0.05


def test_the_statistic_uses_the_larger_variance():
    def both(values):
        return values.std(ddof=1) / math.sqrt(len(values)), newey_west_t(values, 21)["se"]

    positive, negative = _ar1(0.3), _ar1(-0.3)
    iid, newey_west = both(positive)
    assert newey_west > 1.2 * iid
    assert larger_se(positive) == pytest.approx(newey_west, rel=1e-12)
    assert gate_t(positive) == pytest.approx(positive.mean() / newey_west, rel=1e-12)
    iid, newey_west = both(negative)
    assert newey_west < 0.9 * iid
    assert larger_se(negative) == pytest.approx(iid, rel=1e-12)
    assert gate_t(negative) == pytest.approx(negative.mean() / iid, rel=1e-12)
    # Columns are scored one by one, as the simulation needs.
    assert larger_se(np.c_[positive, negative]) == pytest.approx(
        [larger_se(positive), larger_se(negative)])


def test_a_study_cannot_choose_the_lag():
    assert NW_LAG == 21
    days, excess = [date(2027, 1, 4)], [0.0]
    for call in (lambda **lag: gate_t(np.zeros(3), **lag),
                 lambda **lag: larger_se(np.zeros(3), **lag),
                 lambda **lag: history_screen(days, {"a": excess}, [], census_n=1, **lag),
                 lambda **lag: clean_test(days, excess, clean_start=days[0], looks=1, **lag),
                 lambda **lag: _registration(**lag)):
        for name in ("lag", "nw_lag"):
            with pytest.raises(TypeError, match="unexpected keyword"):
                call(**{name: 5})
    for function in (gate_t, larger_se, history_screen, clean_test, Registration, register):
        parameters = inspect.signature(function).parameters.values()
        assert not any("lag" in row.name or row.kind is row.VAR_KEYWORD for row in parameters)


def test_decisions_take_the_first_boundary_crossed():
    assert clean_decisions([3.30]).tolist() == [1]
    assert clean_decisions([3.29]).tolist() == [0]
    assert clean_decisions([[1, 2.95, -1], [1, -0.01, 5], [0, 0, 0]]).tolist() == [2, -2, 0]
    with pytest.raises(ValueError, match="five finite looks"):
        clean_decisions([1, 1, 1, 1, 1, 1])


# The same rule on daily series, as a study calls it.

def _weekdays(start, end):
    count = (end - start).days
    return [day for day in (start + timedelta(days=i) for i in range(count)) if day.weekday() < 5]


def _daily(rng, days, ir):
    noise = rng.standard_normal(len(days))
    noise = (noise - noise.mean()) / noise.std(ddof=1)
    return 0.01 * (noise + ir / math.sqrt(252))


def test_history_screen_uses_the_best_variant_and_its_last_three_folds():
    folds = [Fold(i, date(2008 + i, 1, 1), date(2010 + i, 1, 1), date(2011 + i, 1, 1))
             for i in range(8)]
    days = _weekdays(date(2010, 1, 2), date(2018, 1, 1))
    rng = np.random.default_rng(5)
    good, weak = _daily(rng, days, 1.0), _daily(rng, days, 0.1)
    result = history_screen(days, {"good": good, "weak": weak}, folds, census_n=400)
    assert result["best_variant"] == "good" and result["passes"]
    # Deflated Sharpe is still reported, and would have refused this family.
    assert result["variants"]["good"]["deflated_sharpe"] < 0.95
    recent = np.asarray([day > date(2015, 1, 1) for day in days])
    faded = np.where(recent, -0.0001, good + 0.0004)
    result = history_screen(days, {"faded": faded}, folds, census_n=1)
    assert result["variants"]["faded"]["one_sided_t"] > 1.75 and not result["passes"]
    with pytest.raises(ValueError, match="one to 5 variants"):
        history_screen(days, {str(i): good for i in range(6)}, folds, census_n=1)


def test_clean_test_scores_each_look_on_its_own_window_only():
    start = date(2027, 1, 4)
    days = _weekdays(start, date(2029, 7, 10))
    rng = np.random.default_rng(6)
    first = _daily(rng, [day for day in days if day < date(2029, 1, 4)], 2.2)
    rest = np.zeros(len(days) - len(first)) + 0.002
    excess = np.r_[first, rest]
    one = clean_test(days, excess, clean_start=start, looks=1)
    assert one["status"] == "continue" and one["z"][0] == pytest.approx(
        2.2 * math.sqrt(len(first) / 252))
    two = clean_test(days, excess, clean_start=start, looks=2)
    assert (two["status"], two["decided_at_look"], two["z"][0]) == ("pass", 2, one["z"][0])
    assert clean_test(days, -excess, clean_start=start, looks=2)["decided_at_look"] == 1
    with pytest.raises(ValueError, match="needs 3.0 clean years"):
        clean_test(days, excess, clean_start=start, looks=3)
    unfinished = [day for day in days if day < date(2029, 1, 4)]  # the window's last session is in
    with pytest.raises(ValueError, match="a session from 2029-01-04"):
        clean_test(unfinished, first, clean_start=start, looks=1)
    with pytest.raises(ValueError, match="too few sessions"):
        clean_test(days[::2], excess[::2], clean_start=start, looks=1)


def test_one_marker_per_family_and_look_for_one_frozen_variant(tmp_path):
    identity = RunIdentity("r1", "source", "parameters", "v4", {"c": "h"}, "data-1", None)
    later = RunIdentity("r2", "source", "parameters", "v4", {"c": "h"}, "data-2", None)
    other = RunIdentity("r3", "source", "changed", "v4", {"c": "h"}, "data-2", None)
    with pytest.raises(ValueError, match="look 1 first"):
        open_clean_look(tmp_path, "fam-a", 2, identity)
    open_clean_look(tmp_path, "fam-a", 1, identity)
    with pytest.raises(HoldoutAlreadyOpened):
        open_clean_look(tmp_path, "fam-a", 1, identity)
    with pytest.raises(ValueError, match="frozen variant"):
        open_clean_look(tmp_path, "fam-a", 2, other)
    open_clean_look(tmp_path, "fam-a", 2, later)
    with pytest.raises(ValueError, match="five looks"):
        open_clean_look(tmp_path, "fam-a", 6, later)


# Registration.

def _registration(name="fam-1", **changes):
    row = {"family": name, "mechanism": f"mechanism {name}", "data_source": "filings",
           "variants": ("a",), "plausible_ir": 1.5, "ir_reason": "published, halved",
           "registered_on": date(2027, 1, 4), "clean_start": date(2024, 10, 2),
           "costs": COSTS, "long_only": True}
    return Registration(**row | changes)


def test_registration_refuses_a_sixth_variant_and_a_fifth_family_a_year(tmp_path):
    ledger = tmp_path / "families.jsonl"
    register(ledger, _registration(variants=("a", "b", "c", "d", "e")))
    with pytest.raises(ValueError, match="at most 5 variants"):
        register(ledger, _registration(variants=("f",)))
    with pytest.raises(ValueError, match="belong to family 'fam-1'"):
        register(ledger, _registration("renamed", mechanism=" Mechanism  FAM-1"))
    with pytest.raises(ValueError, match="at most 5 variants"):
        register(ledger, _registration("old", tried_before=23))
    for name in ("fam-2", "fam-3", "fam-4"):
        register(ledger, _registration(name))
    register(ledger, _registration("fam-2", variants=("b",)))  # an old family is not a new one
    with pytest.raises(ValueError, match="2027 already has 4 families"):
        register(ledger, _registration("fam-5"))
    register(ledger, _registration("fam-5", registered_on=date(2028, 1, 3)))
    assert [json.loads(line)["family"] for line in ledger.read_text().splitlines()] == [
        "fam-1", "fam-2", "fam-3", "fam-4", "fam-2", "fam-5"]


def test_registration_needs_half_power_through_the_whole_gate(tmp_path):
    ledger = tmp_path / "families.jsonl"
    # A single 5% t-test on 15 years has 93% power at IR 0.8; the whole gate about 20%.
    with pytest.raises(ValueError, match="whole gate has 2.*% power at IR 0.8"):
        register(ledger, _registration(plausible_ir=0.8))
    assert not ledger.exists()
    row = register(ledger, _registration(plausible_ir=1.2))
    assert MIN_POWER <= row["gate_power"] == gate_power(1.2, 1) < 0.53
    # Five variants cost power: IR 1.2 falls just short, 1.25 is enough.
    five = ("a", "b", "c", "d", "e")
    with pytest.raises(ValueError, match="power at IR 1.2"):
        register(ledger, _registration("fam-2", plausible_ir=1.2, variants=five))
    register(ledger, _registration("fam-2", plausible_ir=1.25, variants=five))


def test_registration_refuses_a_backdated_cost_and_a_reused_window():
    with pytest.raises(ValueError, match="registered on or after 2026-12-23"):
        _registration(registered_on=date(2026, 12, 22))
    with pytest.raises(ValueError, match="forward data only"):
        _registration(window_already_opened=True)


# A rank IC is not an edge.

def _cross_section(seed, periods, names, edge):
    """Lognormal returns with one expected return per name; ``edge`` rewards the second score."""
    rng = np.random.default_rng(seed)
    volatility = 0.095 * np.exp(0.45 * rng.standard_normal((periods, names)) - 0.45 ** 2 / 2)
    skill = rng.standard_normal((periods, names))
    returns = (np.exp(volatility * rng.standard_normal((periods, names)) - volatility ** 2 / 2)
               * (1 + edge * skill) - 1)
    period = np.repeat(np.arange(periods), names)
    return period, volatility.ravel(), skill.ravel(), returns.ravel()


def test_equal_expected_returns_fail_the_mean_return_check_despite_a_rank_ic():
    period, volatility, _, returns = _cross_section(7, 188, 1_450, 0.0)
    result = volatility_neutral_spread(period, -volatility, returns, volatility)
    assert result["rank_ic_t"] > 10  # looks like a signal
    assert not result["positive"] and abs(result["one_sided_t"]) < 3


@pytest.mark.slow
def test_mean_return_check_size_and_power():
    def passes(edge, seeds):
        counts = np.zeros(2)
        for seed in range(1_000, 1_000 + seeds):
            period, volatility, skill, returns = _cross_section(seed, 24, 200, edge)
            counts += [volatility_neutral_spread(period, score, returns, volatility)["positive"]
                       for score in (skill, -volatility)]
        return counts / seeds
    # 2,000 seeds put the size at 4.8% for an unrelated score and 6.1% for low volatility,
    # and the power at 87%.
    assert np.all(passes(0.0, 400) <= 0.05 + 3 * math.sqrt(0.05 * 0.95 / 400))
    assert passes(0.005, 100)[0] >= 0.75


# Skill and money.

def test_a_random_book_scores_zero_on_skill_and_a_plain_equal_weight_flatters_it():
    rng = np.random.default_rng(8)
    periods, names = 2_000, 600
    mdv60 = 10 ** rng.uniform(6.1, 9, names)
    volatility, beta = rng.uniform(0.01, 0.06, names), rng.uniform(0.3, 2.0, names)
    cells = np.tile(match_cells(mdv60, volatility, beta), (periods, 1))
    market = rng.normal(0.002, 0.01, periods)
    returns = beta * market[:, None] + volatility * rng.standard_normal((periods, names))
    # A random book that only buys high-beta names: no stock picking, plenty of beta.
    pool, weights = np.flatnonzero(beta > 1.5), np.zeros((periods, names))
    for row in weights:
        row[rng.choice(pool, 20, replace=False)] = 1 / 20
    skill = skill_excess(weights, returns, cells)
    plain = (weights * returns).sum(axis=1) - returns.mean(axis=1)
    t = lambda x: x.mean() / x.std(ddof=1) * math.sqrt(len(x))  # noqa: E731
    assert abs(t(skill)) < 2 < t(plain)
    whole_cell = (cells[0] == cells[0, 0]).astype(float)
    whole_cell /= whole_cell.sum()
    assert skill_excess(np.tile(whole_cell, (periods, 1)), returns, cells) == pytest.approx(
        np.zeros(periods), abs=1e-15)


def test_match_cells_splits_only_groups_large_enough_to_compare():
    rng = np.random.default_rng(9)
    cells = match_cells(np.full(300, 1e7), rng.random(300), rng.random(300))
    assert np.unique(cells, return_counts=True)[1].tolist() == pytest.approx([33] * 9, abs=1)
    small = match_cells(np.r_[np.full(12, 1e7), np.full(3, 1e9)], rng.random(15), rng.random(15))
    assert np.unique(small[:12], return_counts=True)[1].min() >= 5
    assert small[12:].tolist() == [-1] * 3  # three names cannot be a comparator
    with pytest.raises(ValueError, match="no matched comparator"):
        skill_excess(np.r_[np.zeros(14), 1.0][None], np.zeros((1, 15)), small[None])


def _hold_etf(view, session):
    return {"ETF": 1.0}


def test_the_index_etf_scores_zero_on_money():
    days = _weekdays(date(2025, 1, 6), date(2025, 6, 30))
    close = 500 * np.cumprod(1 + np.random.default_rng(10).normal(0.0005, 0.01, len(days)))
    source = PriceSource.declared(
        source="fixture",
        bars=[Bar("ETF", day, px, px, px, px, 5e7)
              for day, px in zip(days, close.tolist(), strict=True)],
        dividends=[Dividend("ETF", days[-1], 7.0,
                            datetime(2025, 6, 1, tzinfo=timezone.utc))])
    data, universe = MarketData(source), Universe(source, (ListingInterval("ETF", days[0]),))
    book = PortfolioStrategy("etf", "at_close", _hold_etf, (days[30],), FillPoint.close_auction(),
                             close_as_indication=True, dividend_withholding=0.30)
    ledger = simulate_portfolio(book, data, universe, days[30:], COSTS, Benchmark("cash"))
    excess = money_excess(ledger, data, "ETF")
    # Its own purchase cost once; that small cash debit then moves a daily return by under 1e-6.
    assert -0.0005 < excess[0] < 0
    assert excess[1:] == pytest.approx(np.zeros(len(excess) - 1), abs=1e-6)
    untaxed = simulate_portfolio(
        PortfolioStrategy("etf", "at_close", _hold_etf, (days[30],), FillPoint.close_auction(),
                          close_as_indication=True),
        data, universe, days[30:], COSTS, Benchmark("cash"))
    with pytest.raises(ValueError, match="withholding"):
        money_excess(untaxed, data, "ETF")
    flat = simulate_portfolio(book, data, universe, days[30:],
                              CostSelection("baseline_v1", ("ibkr_size_v1",)), Benchmark("cash"))
    with pytest.raises(ValueError, match="size-aware"):
        money_excess(flat, data, "ETF")


# Costs.

@pytest.mark.parametrize("kind,at", [("open_auction", None), ("close_auction", None),
                                     ("intraday_bar", "11:00")])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_size_cost_reproduces_the_stored_fee_table_exactly(side, kind, at):
    for session in (date(2026, 3, 2), date(2026, 10, 12), date(2027, 1, 4)):
        for shares in (0.4, 1.0, 33.0, 250.5, 4_000.0):
            for price in (0.2, 7.5, 30.0, 480.0):
                stored = charge("ibkr_pro_tiered_v1", side=side, qty=shares, price=price,
                                fill_kind=kind, instrument="stock", session_date=session)
                cost = calculate("ibkr_size_v1", side=side, notional=shares * price,
                                 fill_price=price, mdv60=1e7, daily_volatility=0.03,
                                 session_date=session, fill_kind=kind, at=at,
                                 fractional_shares=True, traded_shares=shares)
                assert cost.total - cost.slippage == pytest.approx(stored.total_usd, abs=1e-9)
                assert (cost.commission, cost.sec, cost.taf) == (
                    stored.commission, stored.sec_fee, stored.finra_taf)
