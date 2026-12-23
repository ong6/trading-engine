---
plan: P28
title: Research gate that can recognise a realistic edge
status: approved
opened: 2026-12-23
owner_decision: approved 2026-12-23 by the owner's delegation to the orchestrator; replaces the DSR gate for new studies with a family screen plus a sequential clean-data test, at most four families a year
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

The rule passes, for daily excess without serial correlation:

| | Dead family | IR 0.5 | IR 0.8 | IR 1.2 | IR 2.0 |
|---|---|---|---|---|---|
| Passes the whole gate | 0.41% | 4.5% | 18% | 49% | 95% |

These are the numbers of the statistic adopted on 2026-12-23 ("Deviation" below). The plan was
approved on 0.48%, 6%, 21%, 53% and 96%, from a statistic that assumed no serial correlation. Its
6% at IR 0.5 was also wrong for a real edge with honest history, which passed 5.0%; with 30% false
history it was 5.9%.

## Scope

1. `farm/study/gate.py` (new) and `farm/study/protocol.py`:
   - *Family*: one mechanism on one data source, at most five variants. A reworked closed idea
     stays in its old family.
   - *Statistic*: mean ÷ standard error, for the history t and every clean z. The variance is the
     larger of the iid one and a Newey-West one with a fixed 21-session lag.
   - *History screen*: the best variant's calendar-day net excess has t ≥ 1.75 and its last three
     folds sum above zero. DSR is still reported and no longer gates.
   - *Clean test*: one frozen variant. Pass at z ≥ 3.30, 2.95, 2.70, 2.50, 2.33 with 2.0, 2.5, 3.0,
     3.5, 4.0 clean years. Stop when z < 0 at any look. One marker per family and look.
   - *Cap*: registration refuses a sixth variant and a fifth family in a calendar year.
2. `farm/study/gate.py` power check: registration states a plausible IR and is refused when the
   whole gate, not a single t-test, has under 50% power.
3. `sim/costs/ibkr_size_v1.py`: cost from order dollars, price, daily volume, volatility, venue,
   time of day and side, using the stored fee table, public execution statistics and published
   auction impact. Harsher case `ibkr_size_harsh_v1`: 75th-percentile spread and double impact. New
   registrations only. `farm/study/cost_acceptance.py` checks it against later public reports. See
   "Cost model" below.
4. `farm/study/benchmark.py`: two comparisons. *Skill* is gross return minus a tier-, volatility-
   and beta-matched equal weight. *Money* is net return at real order sizes and after dividend
   withholding, minus an index ETF after its own withholding.
5. `farm/study/stats.py`: a volatility-neutral mean-return spread before cost, required positive
   before any portfolio-construction work.
6. `farm/study/report.py`: every trial prints gross, cost and net; a long-only study on
   survivor-biased history prints `CAN KILL, CANNOT PASS`.
7. `docs/change/backtest-standard.md`: the rules above.

## Measured gate

One million simulated families per column, seed 28, by `simulate_gate`; standard errors in
brackets. The world was fixed by the evidence before the module existed: five variants correlated
0.6, siblings at 0.6 of the best IR, 15 yearly folds, and 30% of all families with a false +1.0 IR
in history only. The honest row drops that last assumption. No serial correlation.

| | Dead family | IR 0.5 | IR 0.8 | IR 1.2 | IR 2.0 |
|---|---|---|---|---|---|
| Honest history | 0.12% (0.00) | 4.5% (0.02) | 17.8% (0.04) | 49.3% (0.05) | 94.8% (0.02) |
| 30% false history | 0.41% (0.01) | 5.3% (0.02) | 18.5% (0.04) | 49.6% (0.05) | 94.8% (0.02) |

- A dead family whose history always lies passes 1.09% (0.01), against the 1.25% cap.
- With a known variance the clean boundary alone passes 1.24% by numerical integration.
- The registration power check uses the same statistic and assumes honest history and no serial
  correlation. Five variants on 15 years have 49.6% at IR 1.2, which is refused, and 53.8% at 1.25.
  On 8 years an IR of 1.2 has 44% and is refused.
- The mean-return check calls a spread positive at a one-sided 5% t. On 2,000 seeds with equal
  expected returns it passes 4.8% (0.5) for an unrelated score and 6.1% (0.5) for low volatility.

## Deviation, 2026-12-23: a variance that allows for serial correlation

The approved statistic assumed daily excess without serial correlation. With positive correlation
its false-pass rate breaks the 1.25% cap. No study had been registered and no outcome seen, so the
change is a design choice. Every threshold stays.

**Adopted:** the history t and every clean z use the larger of the iid variance and a Newey-West
one (Bartlett weights, 21 lags). The lag is one trading month, the longest holding period the gate
is meant for. It was fixed before any rate was computed and no other lag was tried. It is a
constant in `gate.py` that a study cannot pass in.

Pass rates on 200,000 families of daily AR(1) paths, 15 years of history and four clean, by
`python -m farm.study.gate_paths --rho 0.1`; standard errors in brackets. Power columns are for 30%
false history.

| Correlation | Statistic | Dead, 30% false history | Dead, all false history | IR 0.8 | IR 1.2 |
|---|---|---|---|---|---|
| −0.1 | iid only | 0.19% (0.01) | 0.58% (0.02) | 18.6% (0.09) | 53.0% (0.11) |
| −0.1 | **adopted** | 0.19% (0.01) | 0.57% (0.02) | 18.4% (0.09) | 52.7% (0.11) |
| 0 | iid only | 0.46% (0.02) | 1.21% (0.02) | 20.0% (0.09) | 51.8% (0.11) |
| 0 | **adopted** | 0.41% (0.01) | 1.07% (0.02) | 18.5% (0.09) | 49.5% (0.11) |
| 0.1 | iid only | 0.89% (0.02) | 2.19% (0.03) | 21.3% (0.09) | 50.9% (0.11) |
| 0.1 | **adopted** | 0.57% (0.02) | 1.46% (0.03) | 16.5% (0.08) | 43.6% (0.11) |
| 0.2 | iid only | 1.57% (0.03) | 3.60% (0.04) | 22.8% (0.09) | 49.8% (0.11) |
| 0.2 | **adopted** | 0.65% (0.02) | 1.65% (0.03) | 13.6% (0.08) | 36.1% (0.11) |

Limits:

- The 1.25% cap holds at every correlation tested, up to 0.2, when 30% of families have false
  history.
- It does **not** hold when all history is false and correlation is positive: 1.46% at 0.1 and
  1.65% at 0.2.
- Correlation above 0.2, and any shape other than AR(1), was not measured.
- Without correlation, power is 2.5 points below the approved plan at IR 0.8 and 3.5 at IR 1.2.
  This was accepted with the change. Correlation of 0.2 takes IR 1.2 down to 36%, which the
  registration power check does not see.

## Cost model

Two documents described the same missing profile: item 3 above, and a measured cost model with a
spread by tier and time of day. They are one profile, frozen on 2026-12-23. One side costs:

| Fill | Spread | Size impact | Largest order |
|---|---|---|---|
| Auction | none | larger of the published auction impact and 0.7 × daily volatility × √(order ÷ MDV60) | 5% of the opening minute or closing auction |
| Continuous, 10:00 on | midpoint of public effective and quoted half-spread | 0.7 × daily volatility × √(order ÷ MDV60) | 1% of MDV60 |
| Continuous, before 10:00 | that × the tier's measured morning ratio | same | 0.25% of MDV60 |
| Harsher case | 75th-percentile quoted half-spread, same ratio | doubled | same |

IBKR fees are added from the stored table, including the USD 0.35 minimum.

| MDV60 | Midpoint, bp | Harsher, bp | Ratio 09:30–09:34 | Ratio 09:35–09:59 |
|---|---:|---:|---:|---:|
| < 1M | 33.05 | 106.3 | 2.22 | 1.79 |
| 1–5M | 19.5 | 49.6 | 3.55 | 2.71 |
| 5–20M | 11.2 | 27.1 | 4.91 | 3.17 |
| 20–50M | 7.35 | 16.7 | 4.57 | 2.95 |
| 50–250M | 5.3 | 12.0 | 6.19 | 3.16 |
| > 250M | 2.85 | 6.5 | 4.31 | 2.08 |

Sources: Rule 605 files of [Jane Street](https://www.janestreet.com/execution-quality-reports/) and
[HRT](https://external.s3.com/rule605/hrtf/) for September 2026 (4,261 common stocks at USD 5 or
more); morning ratios from a spread estimator on one-minute bars, each bucket's median over the
time-weighted 10:00–15:49 medians; auction impact from
[Goyal, Jegadeesh and Wu](https://jfqa.org/wp-content/uploads/2026/01/25551_Price_Impact.pdf), mean
of NYSE and Nasdaq; auction volume shares from two years of minute and daily volume.

Where the two documents disagreed:

| Question | Choice | Reason |
|---|---|---|
| Spread level: minute-bar estimate or Rule 605 midpoint | Rule 605 midpoint | Public, wider sample, and higher in every tier but 50–250M (5.3 against 6.1 bp) |
| Auction impact: published constants or the volatility rule | The larger, order by order | The published one is higher at the open and the volatility rule usually at the close |
| Size impact on continuous fills | Charged | One document charged none, which is the kinder choice |
| Harsher case: 75th percentile and double impact, or quoted spread doubled before 10:00 | The first, with the measured morning ratio | The second is cheaper than its own primary case before 10:00 (31 against 55 bp at USD 5–20M) |
| Sales tax on commission | Left out | It was assumed, and fees must equal the stored table; about 0.3 bp on USD 1,000 |
| Discount for patient limit orders | Left out; limit fills are refused | The discount was an assumption |

Choices neither document made, all on the dear side: a continuous half-spread is at least half a
cent; an ETF pays the stock spread of its tier, because its morning ratio is unmeasured; an order
without 20 prior returns or a median volume is not filled and is counted; an event order over the
cap is not filled, and a portfolio trades up to the cap.

Rules: the profile is absent from the registry books and accounts use, so they keep their current
one. Registration and the study report refuse it for a study registered before the freeze. It is
never used to re-judge a closed verdict. `accept_spreads` must pass on the October and November 2026
files (within 25% in every tier above USD 1M, both months), and `record_acceptance` stores the
result. Until then every registration and report using the profile prints "cost profile not yet
accepted"; this does not block registration. Preview only: with one firm's October file, the frozen midpoint is within 8% in all
five tiers.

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

`tests/test_costs_ibkr_size.py` passes: frozen hashes, caps, study use and the acceptance check.

## Budget

Five commits, about 700 lines including tests, plus about 600 for the merged cost model. Nothing
changes in the nightly.

## Risks

- *Moving the goalposts.* The false-pass rate rises from about zero to 0.5% per dead family. The
  guard is that old kills stay closed and the deciding data has not been seen.
- *Slow answers.* An IR of 0.5 needs about 11 clean years for even odds at a 5% test. No gate fixes
  that; the power check refuses such studies up front.
- *Cheaper costs flatter weak ideas.* The profile is frozen before use, serves new registrations
  only, and an auction order is still charged for its size.
- *Contaminated clean data.* The 1.25% cap assumes unbiased clean data. A family that has already
  opened its window starts from forward data only.
- Rollback: the gate is a new module; removing its call restores the current rule.
