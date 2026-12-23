"""The size-aware IBKR profile: frozen numbers, caps, study use, and the acceptance check."""
import math
from datetime import date, timedelta

import pytest

from farm.study import cost_acceptance
from farm.study.benchmark import Benchmark
from farm.study.cost_acceptance import MIN_NAMES, accept_spreads, rule605_half_spreads
from farm.study.costs import PROFILES, CostSelection
from farm.study.data import Bar, MarketData, PriceSource
from farm.study.gate import CANNOT_PASS, Registration, register
from farm.study.report import build_report, gross_cost_net, markdown
from farm.study.simulate import simulate_events, simulate_portfolio
from farm.study.spec import EventStrategy, ExitRule, FillPoint, Order, PortfolioStrategy
from farm.study.universe import ListingInterval, Universe
from sim.costs import PROFILES as BOOK_PROFILES
from sim.costs import charge
from sim.costs.ibkr_size_v1 import (
    IBKR_SIZE_HARSH_V1,
    IBKR_SIZE_V1,
    MIDPOINT_BPS,
    TIERS,
    volume_cap_usd,
)

SESSION = date(2026, 10, 12)
COSTS = CostSelection("ibkr_size_v1", ("ibkr_size_harsh_v1",))
MONTHS = ("202610", "202611")


def _cost(profile=IBKR_SIZE_V1, **changes):
    order = {"side": "buy", "notional": 5_000, "price": 30.0, "mdv60": 1e7,
             "daily_volatility": 0.03, "fill_kind": "close_auction", "session_date": SESSION}
    return profile.cost(**order | changes)


def test_profiles_are_frozen_and_no_book_can_select_them():
    assert {name: PROFILES[name].sha256 for name in ("ibkr_size_v1", "ibkr_size_harsh_v1")} == {
        "ibkr_size_v1": "ff24156df971a9636ffb8506293ab133c87f5cb6baea57db916f2573654bce71",
        "ibkr_size_harsh_v1": "b02807d1cee0dd5f5d7d25ad95642f03160e7172cc9745723862159e73f8ae75",
    }
    assert set(BOOK_PROFILES) == {"baseline_v1", "ibkr_pro_tiered_v1"}


def test_fees_are_the_stored_schedule_to_the_last_digit():
    for shares in (0.4, 33.0, 4_000.0):
        stored = charge("ibkr_pro_tiered_v1", side="sell", qty=shares, price=30.0,
                        fill_kind="moo", instrument="stock", session_date=SESSION)
        assert _cost(side="sell", notional=shares * 30, shares=shares,
                     fill_kind="moo").fees == stored


def test_an_auction_pays_no_spread_and_the_larger_impact():
    close, opening = _cost(), _cost(fill_kind="open_auction")
    root = math.sqrt(5_000 / 1e7)
    assert close.spread_bps == opening.spread_bps == 0
    assert close.impact_bps == pytest.approx(0.7 * 300 * root)  # above the published 9.95
    assert opening.impact_bps == pytest.approx(65.5 * root / 0.1)  # published, above 0.7 sigma
    quiet = _cost(daily_volatility=0.01)
    assert quiet.impact_bps == pytest.approx(9.95 * root / 0.1)
    assert close.total_usd == pytest.approx(close.fees.total_usd + 5_000 * close.impact_bps / 1e4)


def test_a_continuous_fill_pays_the_tier_spread_scaled_by_the_clock():
    spread = {at: _cost(fill_kind="intraday_bar", at=at).spread_bps
              for at in ("09:30", "09:34", "09:35", "09:59", "10:00", "15:59")}
    assert spread["09:30"] == spread["09:34"] == pytest.approx(11.2 * 4.91)
    assert spread["09:35"] == spread["09:59"] == pytest.approx(11.2 * 3.17)
    assert spread["10:00"] == spread["15:59"] == 11.2
    # A USD 2 stock cannot trade inside half a cent whatever its tier says.
    assert _cost(fill_kind="market", at="11:00", price=2.0).spread_bps == pytest.approx(25)
    for bad in ({"at": None}, {"at": "09:29"}, {"at": "16:01"}, {"fill_kind": "limit"}):
        with pytest.raises(ValueError):
            _cost(**{"fill_kind": "market", "at": "11:00"} | bad)
    for bad in ({"mdv60": 0}, {"daily_volatility": math.nan}, {"notional": 0}):
        with pytest.raises(ValueError):
            _cost(**bad)


def test_the_harsher_case_always_costs_more():
    for mdv60 in (5e5, 3e6, 1e7, 3e7, 1e8, 1e9):
        for kind, at in (("moo", None), ("moc", None), ("market", "09:31"), ("market", "09:45"),
                         ("market", "12:00")):
            for notional in (100, 1_000, 10_000):
                order = {"mdv60": mdv60, "fill_kind": kind, "at": at, "notional": notional}
                assert _cost(IBKR_SIZE_HARSH_V1, **order).total_usd > _cost(**order).total_usd


def test_volume_caps():
    cap = lambda kind, at=None, **k: volume_cap_usd(mdv60=1e7, fill_kind=kind, at=at, **k)  # noqa: E731
    assert cap("market", "10:00") == pytest.approx(100_000)
    assert cap("market", "09:59") == pytest.approx(25_000)
    assert cap("moo") == pytest.approx(0.05 * 0.011 * 1e7)
    assert cap("moc") == pytest.approx(0.05 * 0.18 * 1e7)
    assert cap("moc", auction_volume_usd=300_000) == pytest.approx(15_000)


# Study use.

DAYS = [day for day in (date(2026, 1, 5) + timedelta(days=i) for i in range(60))
        if day.weekday() < 5]


def _market(volume=200_000, first=0, survivor_status="point_in_time"):
    prices = [50 * (1.03 if i % 2 else 1.0) for i in range(len(DAYS))]
    source = PriceSource.declared(source="fixture", survivor_status=survivor_status, bars=[
        Bar("AAA", day, px, px, px, px, volume)
        for day, px in list(zip(DAYS, prices, strict=True))[first:]])
    return MarketData(source), Universe(source, (ListingInterval("AAA", DAYS[0]),))


def _buy(view, session):
    return [Order("AAA", "long", FillPoint.close_auction(),
                  ExitRule.after_n_sessions(1, at=FillPoint.open_auction()), 7_000)]


def _events(data, universe, window):
    return simulate_events(EventStrategy("buy", "pre_open", _buy, 1, 7_000), data, universe,
                           window, COSTS, Benchmark("cash"))


def test_events_are_charged_capped_and_counted():
    data, universe = _market()
    ledger = _events(data, universe, DAYS[30:32])
    trade, = ledger.trades
    volatility = data.primary.daily_volatility("AAA", DAYS[30])
    expected = [IBKR_SIZE_V1.cost(
        side=side, notional=trade.shares * price, price=price, mdv60=trade.mdv60,
        daily_volatility=volatility, fill_kind=kind, session_date=day, shares=trade.shares,
    ).total_usd for side, price, kind, day in (
        ("buy", trade.entry_price, "moc", DAYS[30]), ("sell", trade.exit_price, "moo", DAYS[31]))]
    costs = trade.costs_by_profile["ibkr_size_v1"]
    assert [costs["entry"], costs["exit"]] == pytest.approx(expected)
    assert trade.costs_by_profile["ibkr_size_harsh_v1"]["total"] > costs["total"]
    # MDV60 is about USD 10M: USD 7,000 fits the closing auction and not the opening one.
    assert trade.flags == ("exit_over_volume_cap",)
    thin, listed = _market(volume=10_000)
    assert _events(thin, listed, DAYS[30:32]).unfilled_counts == {"volume_cap": 2}
    for unpriced, listed in (_market(first=25), _market(volume=0)):
        assert _events(unpriced, listed, DAYS[30:32]).unfilled_counts == {"cost_inputs_missing": 2}


def _all_in(view, session):
    return {"AAA": 1.0}


def test_a_portfolio_trades_only_up_to_the_cap():
    data, universe = _market(volume=20_000)
    book = PortfolioStrategy("all", "pre_open", _all_in, "daily", FillPoint.close_auction(),
                             initial_capital=20_000)
    ledger = simulate_portfolio(book, data, universe, DAYS[30:33], COSTS, Benchmark("cash"))
    cap = volume_cap_usd(mdv60=data.primary.mdv60("AAA", DAYS[30]), fill_kind="moc")
    assert ledger.days[0].turnover == pytest.approx(cap) and cap < 20_000
    assert "volume_cap" in ledger.days[0].flags
    assert ledger.days[1].gross_exposure > ledger.days[0].gross_exposure
    result = gross_cost_net(ledger)
    assert result["cost_return"] > 0
    assert result["gross_return"] - result["cost_return"] == pytest.approx(result["net_return"])


def _report(data, ledger, registration, **gate):
    row = {"variant": "buy", "benchmark_return": 0.0, "excess_return": 0.0,
           "absolute_net_positive": False, "trades": 1, "one_sided_t": 0.0}
    return build_report(
        identity="a" * 64, data=data, costs=COSTS, benchmark=Benchmark("cash"),
        variants=[row | gross_cost_net(ledger)], folds=[], hard_max_date=DAYS[-1], ledger=ledger,
        runtime_seconds=0.0, worker_count=1, job_count=1, serial_parallel_identical=None,
        registration=registration, **gate)


def test_a_registered_report_prints_gross_cost_net_and_what_history_can_prove():
    data, universe = _market(survivor_status="current_listings_only")
    ledger = _events(data, universe, DAYS[30:32])
    with pytest.raises(ValueError, match="registered on or after"):
        _report(data, ledger, None)
    registration = Registration(
        family="fam", mechanism="m", data_source="d", variants=("buy",), plausible_ir=1.5,
        ir_reason="r", registered_on=date(2027, 1, 4), clean_start=date(2027, 1, 4), costs=COSTS,
        long_only=True)
    report = _report(data, ledger, registration, history={"passes": True})
    text = markdown(report)
    assert f"**{CANNOT_PASS}**" in text and "| Trial | Gross | Cost | Net |" in text
    assert report["gate"]["verdict"] == "passed the history screen; no clean evidence yet"
    with pytest.raises(ValueError, match="survivor-free"):
        _report(data, ledger, registration, history={"passes": True}, clean={"status": "pass"})
    survivor_free, _ = _market()
    clean = _report(survivor_free, ledger, registration, history={"passes": True},
                    clean={"status": "pass"})
    assert clean["gate"]["label"] is None and "clean test: pass" in markdown(clean)


# Acceptance against later public reports.

HEADER = ("Symbol|OrderType|CvrdOrderExctdQty|CvrdOrderExctdAwayQty|ExctdOrderMidPtAvg|"
          "ExctdOrderAvgQuotSprd|AvgEffctvSprdPct\n")


def test_rule605_rows_are_weighted_by_executed_dollars(tmp_path):
    path = tmp_path / "report.txt"
    path.write_text(HEADER
                    + "BRK/B|MXXNN|100|0|10|0.02|0.001\n"
                    + "BRK/B|LYNNN|200|100|10|0.04|0.002\n"
                    + "BRK/B|LNNNN|900|0|10|9|0.1\n"  # not marketable
                    + "BRK/B|MXXNN|900|0|10|9|0.9\n"  # data error
                    + "BRK/B|MXXNN|0|0|10|9|\n")
    (ticker, (effective, quoted)), = rule605_half_spreads([path]).items()
    assert ticker == "BRK.B"
    assert effective == pytest.approx((0.001 + 3 * 0.002) / 4 * 5_000)
    assert quoted == pytest.approx((100 * 0.02 + 300 * 0.04) / 4_000 * 5_000)


def _month(scale, names=MIN_NAMES):
    spreads, mdv60 = {}, {}
    for tier, (floor, middle) in enumerate(zip((2e5, 2e6, 8e6, 3e7, 1e8, 1e9), MIDPOINT_BPS,
                                               strict=True)):
        for index in range(names):
            name = f"T{tier}N{index}"
            mdv60[name], spreads[name] = floor, (middle * scale * 0.5, middle * scale * 1.5)
    return spreads, mdv60


def test_acceptance_needs_every_tier_within_a_quarter_in_both_months():
    result = accept_spreads(dict(zip(MONTHS, (_month(0.81), _month(1.33)), strict=True)))
    assert result["accepted"] and {row["tier"] for row in result["rows"]} == set(TIERS[1:])
    assert not accept_spreads(dict(zip(MONTHS, (_month(1.0), _month(0.79)), strict=True)))["accepted"]
    assert not accept_spreads(dict(zip(MONTHS, (_month(1.0), _month(1.34)), strict=True)))["accepted"]
    sparse = accept_spreads(dict(zip(MONTHS, (_month(1.0), _month(1.0, MIN_NAMES - 1)), strict=True)))
    assert not sparse["accepted"] and sparse["rows"][-1]["effective_bps"] is None
    with pytest.raises(ValueError, match="2 months after 202609"):
        accept_spreads({"202609": _month(1.0), "202610": _month(1.0)})


def test_registrations_and_reports_print_the_acceptance_status(tmp_path, monkeypatch, capsys):
    record = tmp_path / "record.json"
    monkeypatch.setattr(cost_acceptance, "RECORD", record)
    data, universe = _market()
    ledger = _events(data, universe, DAYS[30:32])

    def printed(name):
        registration = Registration(
            family=name, mechanism=name, data_source="d", variants=("buy",), plausible_ir=2.0,
            ir_reason="r", registered_on=date(2027, 1, 4), clean_start=date(2027, 1, 4),
            costs=COSTS, long_only=True)
        row = register(tmp_path / "families.jsonl", registration)
        status = row["cost_acceptance"]
        assert capsys.readouterr().out == f"{name}: {status}\n"
        assert f"**{status}**" in markdown(_report(data, ledger, registration))
        return status

    assert printed("absent") == "cost profile not yet accepted"
    months = dict(zip(MONTHS, (_month(1.0), _month(1.0)), strict=True))
    cost_acceptance.record_acceptance(accept_spreads(months))
    assert printed("passed") == "cost profile accepted on 202610, 202611"
    months[MONTHS[1]] = _month(2.0)
    cost_acceptance.record_acceptance(accept_spreads(months))
    assert printed("failed") == (
        "cost profile not yet accepted: it failed the check on 202610, 202611")
    record.write_text(record.read_text().replace(IBKR_SIZE_V1.sha256, "0" * 64))
    assert printed("other") == "cost profile not yet accepted"  # a result for another profile
