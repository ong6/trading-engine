---
plan: P28
title: Research gate that can recognise a realistic edge
status: proposed
opened: 2026-12-23
owner_decision: replace the DSR gate for new studies with a family screen plus a sequential clean-data test, at most four families a year
---

## Goal

A new study passes or fails on a rule whose false-pass rate and power are both known before it
runs. Order costs depend on order size and venue, skill and money are tested separately, and
survivor-biased history can reject an idea but never pass one. Old verdicts do not change.

## Why now

- With a census N of 389 the DSR > 0.95 gate is close to a guaranteed fail. With 15 years of data
  and the smallest possible family variance, a true information ratio (IR) of 0.5 passes 0.4% of
  the time and 0.8 passes 6%; a one-sided 5% t-test passes 61% and 93%. A family variance four
  times larger takes both DSR figures to zero.
- The variance term punishes a good variant for having bad siblings, so the gate has ranked weaker
  results above stronger ones.
- `baseline_v1` charges by liquidity tier only. For orders of USD 1,000 or more in a closing
  auction it charges roughly 2 to 5 times the fee table plus published impact; for orders under
  about USD 200 it charges too little.
- A rank IC is not an edge. When every simulated stock has the same expected return, ranking by low
  volatility gives a rank IC of 4.8% (t = 29) and a top-quintile excess of 0.5 bp (t = 0.2).

Two independently written simulations agree on the proposed rule:

| | Dead family | IR 0.5 | IR 0.8 | IR 1.2 | IR 2.0 |
|---|---|---|---|---|---|
| Passes the whole gate | 0.48% | 6% | 21% | 53% | 96% |

## Scope

1. `farm/study/gate.py` (new) and `farm/study/protocol.py`:
   - *Family*: one mechanism on one data source, at most five variants. A reworked closed idea
     stays in its old family.
   - *History screen*: the best variant's calendar-day net excess has t ≥ 1.75 and its last three
     folds sum above zero. DSR is still reported and no longer gates.
   - *Clean test*: one frozen variant. Pass at z ≥ 3.30, 2.95, 2.70, 2.50, 2.33 with 2.0, 2.5, 3.0,
     3.5, 4.0 clean years. Stop when z < 0 at any look. One marker per family and look.
   - *Cap*: registration refuses a sixth variant and a fifth family in a calendar year.
2. `farm/study/gate.py` power check: registration states a plausible IR and is refused when the
   whole gate, not a single t-test, has under 50% power.
3. `sim/costs/ibkr_size_v1.py`: cost from order dollars, price, daily volume, venue and side, using
   the stored fee table and published auction impact. Harsher case: 75th-percentile spread and
   double impact. New registrations only.
4. `farm/study/benchmark.py`: two comparisons. *Skill* is gross return minus a tier-, volatility-
   and beta-matched equal weight. *Money* is net return at real order sizes and after dividend
   withholding, minus an index ETF after its own withholding.
5. `farm/study/stats.py`: a volatility-neutral mean-return spread before cost, required positive
   before any portfolio-construction work.
6. `farm/study/report.py`: every trial prints gross, cost and net; a long-only study on
   survivor-biased history prints `CAN KILL, CANNOT PASS`.
7. `docs/change/backtest-standard.md`: the rules above.

## Not in scope

- Re-judging any closed study, or reviving one because its cost would now be lower.
- Opening a sealed window. Each opening stays a separate owner decision.
- Live gates, registered experiments, broker work, or validating costs with real orders.

## Done when

`.venv/bin/python -m pytest -q -W error tests/test_study_gate.py` passes with seeded checks that:

- 20,000 dead families, 30% carrying a false +1.0 IR in history only, pass at most 1.25% each;
- power at IR 0.8, 1.2 and 2.0 is within two points of the table above;
- the equal-expected-return world fails the mean-return check and a planted mean edge passes it;
- a random book scores zero on skill and the index ETF scores zero on money;
- `ibkr_size_v1` reproduces the stored fee table exactly.

## Budget

Five commits, about 700 lines including tests. Nothing changes in the nightly.

## Risks

- *Moving the goalposts.* The false-pass rate rises from about zero to 0.5% per dead family. The
  guard is that old kills stay closed and the deciding data has not been seen.
- *Slow answers.* An IR of 0.5 needs about 11 clean years for even odds at a 5% test. No gate fixes
  that; the power check refuses such studies up front.
- *Contaminated clean data.* The 1.25% cap assumes unbiased clean data. A family that has already
  opened its window starts from forward data only.
- Rollback: the gate is a new module; removing its call restores the current rule.
