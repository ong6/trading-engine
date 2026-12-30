"""Synthetic trades separating the frozen fee schedule from dated disclosures."""
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import pytest

from sim.costs import charge

D = Decimal


def fees(day, shares, price, kind="market", instrument="stock"):
    return charge("ibkr_pro_tiered_v1", side="sell", qty=shares, price=price,
                  fill_kind=kind, instrument=instrument, session_date=date.fromisoformat(day))


@pytest.mark.parametrize("price", [0.01, 0.04, 0.50, 1.00])
def test_frozen_stock_components_against_low_price_branches(price):
    shares = 1000
    market = fees("2026-12-30", shares, price)
    auction = fees("2026-12-30", shares, price, "moo")
    # Posted NSCC/DTC cap and Nasdaq's remove/opening branches below $1.
    clearing = min(0.0002 * shares, 0.005 * shares * price)
    remove = shares * 0.003 * (price if price < 1 else 1)
    opening = shares * (0.0025 * price if price < 1 else 0.0015)
    assert market.clearing_fee == pytest.approx(0.20)
    assert market.exchange_fee == pytest.approx(3.00)
    assert auction.exchange_fee == pytest.approx(1.50)
    assert (market.clearing_fee == pytest.approx(clearing)) == (price >= 0.04)
    assert (market.exchange_fee == pytest.approx(remove)) == (price >= 1)
    assert (auction.exchange_fee == pytest.approx(opening)) == (price >= 1)


@pytest.mark.parametrize("day,official_per_million,frozen_per_million", [
    ("2025-05-13", 27.80, 0), ("2025-05-14", 0, 0),
    ("2026-04-03", 0, 0), ("2026-04-04", 20.60, 20.60),
])
def test_section_31_sale_across_effective_dates(day, official_per_million, frozen_per_million):
    actual = fees(day, 1000, 100).sec_fee
    assert actual == pytest.approx(frozen_per_million / 10)
    assert (actual == pytest.approx(official_per_million / 10)) == (day != "2025-05-13")


@pytest.mark.parametrize("day,instrument,qty,price,official,frozen", [
    ("2025-12-31", "stock", 100_000, 1, 8.30, 9.79),
    ("2026-01-02", "stock", 100_000, 1, 9.79, 9.79),
    ("2026-09-30", "stock", 1000, 0.0001, 0, 0.195),  # sale price below its TAF rate
    ("2026-09-30", "option", 4000, 1, 4000 * 0.00329, 9.79),  # no equity cap on options
    ("2026-10-01", "stock", 100_000, 1, 0, 0),
    ("2026-12-31", "stock", 100_000, 1, 0, 0),
    ("2027-01-04", "stock", 100_000, 1, 9.79, 9.79),
    ("2029-01-02", "stock", 100_000, 1, 11.61, 9.79),  # published schedule, not a fill
])
def test_taf_comparison_with_dated_schedule_a(day, instrument, qty, price, official, frozen):
    actual = fees(day, qty, price, instrument=instrument).finra_taf
    assert actual == pytest.approx(frozen)
    assert actual - official == pytest.approx(frozen - official)


def test_option_calculator_differs_from_current_broker_occ_disclosure():
    charged = fees("2026-12-30", 1000, 1, instrument="option")
    disclosed_occ = D("0.00") * 1000
    assert D(str(charged.occ_fee)) - disclosed_occ == 25


@pytest.mark.parametrize("venue,official,delta", [
    ("CBOE", "0.01248", "7.52"), ("NASDAQOM", "0.020", "0"), ("BOX", "0.022", "-2.00"),
], ids=lambda value: str(value))
def test_flat_option_regulatory_fee_against_december_exchange_rates(venue, official, delta):
    # The calculator does not receive the execution venue.
    charged = fees("2026-12-30", 1000, 1, instrument="option")
    assert D(str(charged.orf_fee)) - 1000 * D(official) == D(delta), venue


def test_frozen_cent_rounding_is_not_exact_decimal_half_up():
    # Use the frozen pass-through, not the later broker disclosure. The ledger
    # debits the total once; rounding the individual components would also be wrong.
    charged = fees("2026-10-20", 3, 2740, "moc")
    components = (D(".35"), 3 * D(".0016"), 3 * D(".00020"), D(".35") * D(".000740"),
                  3 * D(".000003"), 3 * 2740 * D(".0000206"))
    actual = (charged.commission, charged.exchange_fee, charged.clearing_fee, charged.pass_through,
              charged.cat_fee, charged.sec_fee)
    assert actual == pytest.approx(tuple(float(value) for value in components))
    assert sum(components) == D(".525")
    assert sum(components).quantize(D(".01"), rounding=ROUND_HALF_UP) == D(".53")
    assert charged.total_usd == 0.52
