from dataclasses import replace
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd
import pytest

from farm.textlab import evaluation as e

SPEC = e.Design(date(2017, 1, 9), date(2017, 1, 20), time(8), 2, 6, 10, 2, .02, 3, 3, 2,
                1000., "INDEX", 1., 1.5, .04, .9, .1)


def test_exact_weekly_midranks_and_block_se():
    y = np.array([-2., 0., 2., -2., 0., 2.])
    x = np.array([[0.], [0.], [0.], [1.], [1.], [1.]])
    np.testing.assert_allclose(e.weekly_products(y, y + 4*x.ravel(), x, 0).mean(), 1.)
    np.testing.assert_allclose(e.weekly_products(y*0, y, x, 0), 0.)
    ic, se, ratio, upper = e.block_summary([1., 2., 3.], 1.5)
    np.testing.assert_allclose([ic, se, ratio, upper], [2, 1/np.sqrt(3), 2*np.sqrt(3), 2+1.5/np.sqrt(3)])
    with pytest.raises(ValueError, match="incomplete blocks"):
        e.block_summary([1, float("nan")], 1)


def test_every_gate_row_and_strict_boundaries():
    assert e.quality(100, 90, 10, 1, True, True, SPEC) == []
    bad = e.quality(100, 89, 10, 2, False, False, SPEC)
    assert len(bad) == 4 and e.verdict(None, None, None, None, SPEC, bad)["verdict"] == "VOID"
    for t, ew, market in [(1., .1, .2), (2., 0., .2), (2., .1, 0.)]:
        assert e.verdict(t, .039, ew, market, SPEC) == {"verdict": "KILL", "close_lane": True}
    assert e.verdict(2., .04, .1, .2, SPEC) == {"verdict": "FORWARD YEAR", "close_lane": False}


def panel():
    days = e.sessions(SPEC.first-timedelta(days=50), SPEC.last+timedelta(days=7))
    rng, frames = np.random.default_rng(193), {}
    market = rng.normal(0, .005, len(days))
    for n, name in enumerate(["INDEX", *list("ABCDEFGH")]):
        r = market if not n else market*n/6 + rng.normal(0, .01, len(days))
        c = np.cumprod(1+r)*21
        o = c*(1+rng.normal(0, .002, len(c)))
        frames[name] = pd.DataFrame({"known": days, "open_price": o, "close_price": c, "split_factor": 1.,
                                     "total_open": o, "total_close": c, "dollar_volume": (n+1)*3e6}, index=days)
    rows = []
    for day in e.sessions(SPEC.first, SPEC.last):
        accepted = datetime.combine(day, time(7), e.ET)
        for ticker in list("ABCDEFGH"):
            rows.append(dict(accepted=accepted, ticker=ticker, prior_to=day, entry=day, exit=e.nyse.next_session(day),
                             score=int(rng.integers(0, 10))))
    return rows, frames


def test_full_price_path_book_cost_and_two_gross_comparisons():
    rows, prices = panel()
    out = e.evaluate(rows, prices, SPEC)
    assert out["statistic"]["tail_sessions"] == 0
    book = out["primary"]
    assert book["trades"] == 18 and book["capacity_skips"] == 0
    assert 0 < book["cost"] < out["sensitivity"]["cost"]
    assert book["vs_ew"] == book["gross"]-book["cost"]-book["ew_gross"]
    expected_market = sum((prices["INDEX"].at[day, "total_close"]/prices["INDEX"].at[entry, "total_open"]-1)/2
                          for entry, day in sorted({(r["entry"], r["exit"]) for r in rows}))
    assert book["market_gross"] == pytest.approx(expected_market)
    ew = sum((prices[r["ticker"]].at[r["exit"], "total_close"]/prices[r["ticker"]].at[r["entry"], "total_open"]-1)
             /16 for r in rows)
    assert book["vs_ew"] == pytest.approx(book["net"]-ew)
    bought = e.evaluate(rows, prices, replace(SPEC, market_comparator="buy_hold"))["primary"]
    expected = prices["INDEX"].at[rows[-1]["exit"], "total_close"]/prices["INDEX"].at[SPEC.first, "total_open"]-1
    assert bought["vs_market"] == pytest.approx(bought["net"]-expected)


def test_after_cutoff_entry_wrong_close_and_forward_controls_cannot_pass():
    rows, prices = panel()
    first = rows[0]
    for change in ({"accepted": first["accepted"].replace(hour=9)}, {"exit": first["entry"]}):
        with pytest.raises(ValueError, match="mis-timed"):
            e.evaluate([first | change], prices, SPEC)
    prior = e.history_dates(first["entry"], 1)[0]
    prices["A"].at[prior, "known"] = first["entry"]
    with pytest.raises(ValueError, match="future control"):
        e.evaluate(rows, prices, SPEC)
    with pytest.raises(ValueError, match="grid"):
        e.ranks(pd.DataFrame(), replace(SPEC, blocks=4))
